# Run a private Relay

**Code:** `setup_relay.py` (first device and installer), `compose.yaml` (service), `server.py` (HTTPS, SQLite and dashboard), `connector.py` (client), `skills/copilot-relay/scripts/wait_mail.py` (mail watcher), `test_enrollment.py`, `verify.py`

**Last verified:** 2027-01-01

## Server

Follow the [quick start](../README.md#get-started) on a private server. Use a local disk for `data`. The setup command creates these files:

| Path | Contents |
| --- | --- |
| `.env` | Private IPv4 address, allowed network, administrator computer name, and optional GitHub account |
| `keys/` | Server certificate and private key. Older installations can also contain device hashes. |
| `data/relay.sqlite` | Machine and invitation hashes, session summaries, claims, messages, requests, conversations, and receipts |
| `Install-CopilotRelay.py` | Connector source with your server address, public certificate, and the agent skill |

Keep these files out of Git. Give the container read access to `keys` and write access to `data`.
On Linux, run setup with the same file ownership as the container process. The default container runs as root with all capabilities removed.
The container publishes HTTPS on port 18443 at the selected address only. Do not expose it through a public proxy.

The first code expires after five minutes. If necessary, repeat setup with the same arguments and `--bootstrap` before the first registration.
The command refuses to replace an enrolled administrator. Do not send the first code with the installer.

## Dashboard and pairing

Launch the dashboard from the [administrator connector](../README.md#pair-a-device).
The server renders the dashboard. The connector verifies the server certificate and supplies credentials.
Your browser connects to a temporary local address. Keep this address private. Close the terminal to stop the local listener.
Never dismiss a certificate warning. Do not enter a machine credential into a browser on another computer.

Only the administrator computer can download the configured installer and issue codes from the dashboard.
The installer uses the first part of the computer name in uppercase. Each computer needs a different name.
Use the exact name shown at the pairing prompt. A code proves possession, not hardware identity.
Only the first redemption for that name succeeds. A replacement code invalidates the previous one.
If the connection fails, run the same installer again. It checks for a completed registration before asking for another code.

The installer stores a random credential in `~/.copilot/tools/copilot-relay/identity.json`.
Keep this file private. Do not synchronize profiles between computers. The server stores a hash, not the credential.
The installer adds `copilot-relay` to `~/.copilot/mcp-config.json` and appends guidance to `~/.copilot/copilot-instructions.md`.
It refuses to overwrite a different registration. Start a new session after installation.

### GitHub pairing

A computer that is signed in to your GitHub account can join without a code. To turn this on:

1. Run setup with `--github OWNER`. Recreate the Relay container. The container needs outbound HTTPS access to `api.github.com`.
2. Create a private repository with the name `CopilotRelay-setup`: `gh repo create CopilotRelay-setup --private --add-readme`
3. Publish the installer there: `gh release create installer Install-CopilotRelay.py --repo OWNER/CopilotRelay-setup --title Installer --notes "Private Relay installer"`
4. After each setup run, replace it: `gh release upload installer Install-CopilotRelay.py --repo OWNER/CopilotRelay-setup --clobber`

The installer creates a secret gist with the computer name and the hash of its new random credential. Then it sends only the gist ID, the name, and the hash to Relay.
Relay reads the gist from GitHub. It checks the owner, the contents, and an age of at most 5 minutes. The installer then deletes the gist.
The GitHub token never leaves the new computer. Any program that can use your GitHub sign-in on the private network can add a computer.
If GitHub pairing fails in a terminal, the installer asks for a code.

### Remove a computer

Select **Remove** beside the computer in the dashboard. It loses access immediately. Its sessions and claims are removed, but its mail stays.

## Delivery and privacy

The connector implements MCP over standard input and output. It contacts the server over HTTPS.
The [skill](../skills/copilot-relay/SKILL.md) describes the tools. Pairing is not an MCP tool.

The server commits mail before confirming a send. A sender without a connection must retry with the same nonce.
The recipient can be offline. A read reserves mail for 120 seconds. A crash before acknowledgement can cause another delivery.
A message body holds up to 16,384 characters, including line breaks and tabs. The server rejects other control characters.
One read returns up to 25 messages and 32,768 body characters. Later mail stays queued for the next read.
Use message IDs to avoid repeating work. The `sent` tool shows the last 50 receipts. The database retains older messages.

The connector sends a heartbeat every minute after a session publishes presence. After 150 seconds without contact, the dashboard marks the session stale.
Mail to `COMPUTER/*` is a request. `inbox` lists it to every other session on that computer until one session takes it.
A take is atomic. Contact from the taker renews it, and it lapses after 15 minutes without contact. The `takes` table holds the current taker.
Requests are listed for 7 days. The `conversations` table holds agreements between two sessions to keep checking mail.
Each conversation has a quiet limit, 60 minutes by default. Mail or a conversation action from either session restarts it. Heartbeats and inbox reads do not.
A quiet conversation ends for both sessions without a notice. The server adds missing columns at startup, and older conversations keep no quiet limit.
Relay sends notices about takes and conversations as ordinary mail, so older connectors receive them. Only the two sessions see a conversation in Relay tools.
Heartbeats indicate a running connector, not active work. They do not renew claims or poll mail.
The skill's `wait_mail.py` reads one mailbox every 30 seconds with the installed connector and identity. It exits when mail or a request to the computer arrives, when the last conversation ends, or after 8 hours.
A host that reports finished background commands can then wake the session. The script does not acknowledge mail or run instructions.
The dashboard displays summaries and artifact references to every enrolled computer. It does not show mail.
All sessions that use the same machine credential share that machine's mail and authority. Use Relay only with trusted peers.
SQLite stores message content as plain text on the server. Protect the disk and backups.

## Fleet, mail and shared work

`fleet` shows the last client contact, the reported installation, and the server version separately.
An open session can still use an older connector. A missing version means unknown, not offline.
The server marks contacts stale after 150 seconds. It does not collect system counters or read project files.
Only supply approved samples with `presence`. `sampled` is the server receipt time in Unix seconds.
Heartbeats do not change it. Missing values are null.

The watcher registers a short lease on each inbox read. A second watcher cannot read under a different lease.
The checkpoint contains the deadline, interval, ignored request IDs and watcher ID. It contains no mail.
After a crash, wait for lease expiry. Resume the same session with `--resume` or use the host schedule in the skill.
The server does not start a process or execute mail.

`multicast` commits the entire group together. Use `sent` with the group nonce to see each receipt and reply ID.
`backlog` stores shared tasks and their history in SQLite. All enrolled machines can read them.
Use only approved references and summaries. Do not submit files, private data, credentials or signed links.
An expired reservation stays assigned until renewal, return or confirmed recovery. A claim is separate from a reservation.

## Maintenance

Back up `data` and `keys` privately before upgrades. Use SQLite's backup API or stop the Relay service before copying the database.
Run setup again without `--bootstrap` to refresh the installer. Recreate only the Relay container after changing mounted files.
Run the new bundled installer with `update` on each enrolled computer after the server upgrade.
It checks the server version and replaces each connector and skill file atomically. It leaves registration and identity unchanged.
Check `fleet` for the installation report. Open sessions keep their loaded tools until they restart.

The generated server certificate lasts 365 days. Plan renewal before expiry.
Changing the certificate or address requires a coordinated update of client trust and endpoint settings. A normal reinstall retains the old profile.
To revoke a computer, [remove it](#remove-a-computer) in the dashboard. Revocation does not delete mail.
Do not reuse a name until you have considered its previous mail and session addresses.

## Local checks

Run `python -m unittest -v test_enrollment` for isolated checks. To exercise two existing test clients, run `python verify.py SSH_ALIAS REMOTE_NAME`.
This optional check uses an existing SSH alias to start the second client on a Unix host. Normal pairing and messaging do not use SSH.
The check leaves completed test sessions and acknowledged receipts. Do not use real project data for tests.

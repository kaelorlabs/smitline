# Agents

Any agent can ask Smitline to phone someone or join a meeting: it sends a [brief](calls.md#brief) and gets back a [result](calls.md#result). Agents on this computer talk to the loopback daemon directly. Cloud agents such as ChatGPT and Claude cannot reach this computer, so they use the remote connector.

| Agent | Connect with | Setup |
| --- | --- | --- |
| Claude Code, Codex, Cursor | Local MCP over HTTP | `docker exec smitline smitline setup register` prints the command or config entry |
| Claude Desktop | Local MCP over stdio | `docker exec -i smitline smitline mcp`, from the same output |
| Clients that start their own container | Local MCP over stdio | `docker run -i --rm --network host -v smitline:/data ghcr.io/kaelorlabs/smitline mcp`: uses the running `smitline` container's daemon, keys, and calls |
| OpenClaw, Hermes, other MCP clients | Local MCP over HTTP | The URL and `Authorization` header from the same output |
| Agents that run shell commands | CLI | `docker exec smitline smitline call ... --wait` |
| Your own code | REST API or SDKs | `/v1/calls`, `smitline-sdk`, `smitline` (Python) |
| ChatGPT, Claude on the web, other cloud agents | Remote connector | Server mode, below |

The easiest path is to paste the setup prompt from the README into the agent; it follows [SETUP.md](../SETUP.md) and does the registration for you.

## Local MCP server

The console serves MCP over Streamable HTTP at `http://127.0.0.1:8095/mcp`, with a local bearer token, and `smitline mcp` serves the same tools over stdio. These are the tools. A meeting is a call with `channel: "meeting"` and the Zoom, Teams, Google Meet or Daily link as `to`. With `to: "new"`, Smitline starts the meeting itself: it opens a Daily room, waits there, and the call carries the room's link as `to` (and in a `call.room_created` event) for the agent to send people, who join from any browser with no account. This needs `SMITLINE_DAILY_API_KEY`.

| Tool | Purpose |
| --- | --- |
| `start_call` | Start a phone call or meeting from a brief. Returns at once. Safe to send again when its answer is lost: the call already under way comes back (`alreadyStarted`), and nobody is called twice ([one call at a time](calls.md#one-call-at-a-time-to-a-number-or-a-meeting)). |
| `check_call_brief` | Validate a brief without calling. Missing fields come with the question to ask the user. |
| `wait_for_call` | Follow a call live: wait up to `timeoutSeconds` (default 50) and return the call, at once for a request from the call or a status change, otherwise once new talk has gathered (see [following a call live](#following-a-call-live)). Call it again, in the same turn, until the call ends. `since` is the last answer's `live.cursor` (by default `""`, the start). `only: "requests"` wakes for requests alone. It also watches your other calls in progress (`others`, on unless `false`): their unanswered requests come back in `live.otherRequests`. |
| `get_call`, `list_calls` | Read calls without waiting. `list_calls` can show only phone calls or meetings, one number's calls, or one task's. |
| `save_call_note` | After a call, save a short note that later calls can start with (see [earlier calls](calls.md#earlier-calls)). |
| `list_contacts` | The people and businesses Smitline has called or been called by. |
| `send_call_instruction` | Pass new guidance to a call in progress, or with `silent: true` a background note. |
| `reply_to_call_request` | Answer a [request from the call](#requests-from-the-call): `status` as you work, then `done`. |
| `end_call` | Wrap up politely, or cancel a call that has not connected. |
| `transfer_call_to_me` | Ring `SMITLINE_OWNER_PHONE` and connect it to a phone call in progress when the user presses 1; the voice carries on if they don't. |
| `list_voices` | GPT-Live voices with each one's language, and the default voices for phone calls and for meetings. |
| `get_profile`, `update_profile` | Read or update the user's profile: who they are and the people they call. Every phone call gets it as background. `voices` changes the default voice for phone calls or meetings; a call keeps its voice until it ends. |
| `how_to_smitline` | Information about Smitline itself for the user, by `topic`: `overview` (what it is, who makes it and first things to try, the default), `using`, `following` (letting a call run, or following it live), `pricing`, `account`, `troubleshooting` or `rules`. Self-hosted, pricing and account say that the owner pays their own providers, and account reads this installation's calling hours and limits; a hosted service gives its own plans and the account's numbers. Read-only. |
| `get_call_update` | For the [call card](#the-call-card) only, hidden from the model (`_meta.ui.visibility: ["app"]`): the call cut to what the card shows, with its `version` and `nextPollMs`, or just `unchanged: true` when `ifVersion` matches. A read, like `get_call`: it never counts as the agent following the call. |

In the image, `docker exec smitline smitline setup register --json` prints the URL and header and, for each agent, what to run on this computer: a `claude mcp add --transport http --scope user smitline ...` command for Claude Code, a `[mcp_servers.smitline]` block with `url` and `http_headers` for `~/.codex/config.toml`, an entry with `url` and `headers` for `~/.cursor/mcp.json`, and the `docker exec -i smitline smitline mcp` entry for Claude Desktop. It also says how to copy the skill out of the container with `docker cp`. The container cannot write those files itself.

From a checkout, `smitline setup register` adds the server to Claude Code (`claude mcp add --scope user`), Codex (`codex mcp add`), and Cursor (`~/.cursor/mcp.json`) when they are installed, and installs the `call-with-smitline` skill into `~/.claude/skills` and `~/.codex/skills`. Run from WSL, it also registers Claude Desktop (`%APPDATA%\Claude\claude_desktop_config.json`), Cursor, and Claude Code on the Windows side, with a command that starts the server inside WSL (`wsl.exe -d <distro> --exec node .../server.mjs`). For another client, add a stdio server that runs `node <repo>/packages/mcp/src/server.mjs`.

The skill in `.agents/skills/call-with-smitline` teaches agents to write a complete brief with the context of what they and the user are working on, keep the user's profile current, offer a rehearsal on the user's own phone, wait for the result, and report it plainly.

## Following a call live

The agent that placed a call follows it while it runs, in the same turn: once its turn ends, nothing from the call reaches it. It calls `wait_for_call` with `since: ""` (the default), then with the `live.cursor` of each answer, until the call is `completed`, `failed` or `canceled`. An answer comes at once for a request from the call, a status change (`ringing`, `waiting`, `in_progress`) and the end; otherwise about 12 seconds after something new is said, so it holds an exchange or two and following a call takes about five tool calls a minute. The new lines are in `live.transcript`:

```json
{ "status": "in_progress", "live": { "cursor": "14", "transcript": [
  { "speaker": "other", "text": "We only have Friday at 10, would that work?", "at": "2026-10-21T15:02:11Z" }
] } }
```

When the agent knows something the call needs, such as the user's calendar, a document, or a decision made earlier, it steps in with `send_call_instruction` ("Friday at 10 works"), and the voice uses it straight away. It reaches the voice as a note from the user's agent ("From Robin's agent: ..."): the voice acts on it without mentioning it, and tells the people on the call anything in it meant for them at the next pause, never over someone who is speaking. If the call goes wrong, `end_call`. Otherwise it keeps waiting and Smitline runs the conversation. This works for phone calls and meetings, in every MCP client, because it is ordinary tool calls. The skill and the server's MCP instructions teach agents to do this.

Every `start_call` and `wait_for_call` result starts with `next`, a sentence or two on what to do now: follow the call (with the cursor to pass), answer the requests first, or tell the user the outcome and finish `openRequests`. In apps that ask before each tool call, each answer is a click: the agent suggests once, on the first call, that the user set `wait_for_call`, `get_call` and `list_calls`, and the two tools it uses during a call (`send_call_instruction`, `reply_to_call_request`), to always allow, and never `start_call`. The tools' annotations say what each one does, so apps can tell what to ask about: lookups and `wait_for_call` are read-only; `start_call`, `update_profile` and the in-call tools change things; `end_call`, `transfer_call_to_me` and `save_call_note` (which replaces a call's earlier note) are destructive. With an empty `since`, what was already there when the wait began comes after those 12 seconds too, so an agent that keeps asking from the start is not answered at once every time. REST, the SDKs and the CLI keep `since` optional: a wait without it waits for the end and does not count as following, because code that only waits for the result, such as `smitline call --wait`, cannot answer requests.

## The call card

Clients that support MCP Apps (ChatGPT, Claude and others) show what `start_call` returns as a card in the chat (`get_call` answers in text only, so the agent's checks on a call do not add a card each time): who the call is for and its status, then the outcome, summary and details, the recording, and the transcript. It does not show what the call cost; the agent still reads that in the result. While the call is in progress, the user can answer from the card itself, one box at a time: the oldest question from the call that nobody has finished, with how many more wait, whose answer goes to `reply_to_call_request` (as `done`); with no question open, "Tell the call", which sends `send_call_instruction`. One box keeps the card to one main action, with "Open in Smitline" the other, as ChatGPT asks of inline cards. Above the box, each question the card showed stays once it closes, as a short thread: who asked and what, then how it closed ("You replied", "Answered for you" when the agent answered it, or that the person dropped it); notes sent in a row sit under one "You told the call"; messages people gave for the user show as "Sam said…", with the user's reply if they sent one, and never take the box. The card keeps the last three entries and shows the rest on a click. If a question closes while the user is typing a reply, what they typed moves into "Tell the call"; sent from there, it goes with the question and the answer already given, so the voice passes it on as the user's own late answer. The thread lives in the open card: a reload starts it afresh. It works while the agent is busy following the call, which matters in apps that take no message until the agent's turn ends, such as ChatGPT. The card calls these tools itself through the app, so they carry `openai/widgetAccessible`. It takes its colors, fonts and corners from the host's MCP Apps style variables (`hostContext.styles`), so it looks like the app it sits in, and keeps its own for any the host does not send. While the call runs, the card follows it by itself with `get_call_update`, a tool hidden from the model, at the pace the status sets: every 3 seconds while the call starts, rings, waits to be let in or is wrapped up, every 5 seconds while people talk, and never again once it has ended, when it shows the whole transcript. Each ask passes the version the card has (`ifVersion`), so most answers are just `unchanged`. It asks nothing while nobody can see it (the tab is in the background, or the card is scrolled out of sight) and asks once when it is seen again; after 30 minutes it pauses, with a Refresh button. If an ask fails, it keeps what it shows, says "Reconnecting…", and waits longer each time (5, 10, 20, 40 seconds, then a minute, or as long as a refusal says); after two minutes it says it could not refresh, with the time of the last update and a Refresh button. It does not count as the agent following the call. Hosts hand the card copies of the call that may be old (the result that made the card, replayed when the chat opens again; ChatGPT's `toolOutput` and the card's saved `widgetState`), so the card shows a copy only if its `version` is newer than the one it has and its status is not behind: a chat reopened after the call shows how the call ended and asks for nothing, and a card for a call still running shows what it has with "Checking…" and asks once at once. The card is the resource `ui://smitline/call-card-v5.html` (`text/html;profile=mcp-app`): one self-contained page that shows everything as text and loads nothing from elsewhere. It plays a recording only from an https link in the call's `recordingUrl` whose origin the server allows (`createMcpSession({ card: { mediaOrigins } })`; Smitline Cloud passes its own), and offers `callUrl`, when there is one, as "Open in Smitline". Other clients get the same result as text, as before.

## Requests from the call

People on a call can ask the agent that started it for things the voice cannot do itself: change a file, look something up in the user's documents, check a fact only the agent can reach. The brief says what the agent will do, in `canDo`, and agents set it whenever they could help, at least to answer questions about the user's work. It limits *tasks*: a question the voice cannot answer is passed on too, since the agent knows the owner's work, and the agent decides how much to share. Without `canDo` nothing reaches the agent, and the voice says the owner will follow up:

```json
{ "channel": "meeting", "to": "https://zoom.us/j/...", "onBehalfOf": "Sam",
  "objective": "Join the launch review for Sam",
  "canDo": "look things up in the smitline repo and edit its docs" }
```

When someone asks for that, the voice passes it on (anything else it declines) and says it will let them know. The agent's live `wait_for_call` returns at once, with the request in `live.requests`:

```json
{ "status": "in_progress", "live": { "cursor": "52", "requests": [
  { "type": "ask", "id": "r1", "kind": "task", "text": "Add the launch date to the README",
    "askedBy": "Priya", "context": ["meeting: When do we launch?", "meeting: Smitline, can Sam's agent add the launch date to the README?"] }
] } }
```

The agent answers with `reply_to_call_request`, of two types:

- **`status`**, any number of times. The first one says it picked the request up. The voice keeps a status to itself and uses it if someone asks how it is going; `announce: true` has it say the status now, for a question or a blocker. Their answer comes back as a request message of type `add` with the same id.
- **`done`**, once. It closes the request; `ok: false` when it could not be done. The voice tells the person who asked at the next natural pause. Links, code, and numbers go in `details`: a meeting posts them in its chat, and on a phone call the voice reads them out only if asked.

The agent writes its answer as facts for the voice ("Nothing to bring; he arrives at 5"), not as a line for it to read ("I'll tell him…"). The voice says every answer in its own words, in the language the call is in, and keeps one grammatical gender for itself all call, the one its voice sounds: an agent's first-person Hindi once had a female voice switch between "dungi" and "dunga".

**Messages for the user.** When someone gives the voice a message for the user ("tell Sam thanks for coming", "we missed you"), the voice says itself that it will pass it on, with no "one moment", and carries on. The message is noted as a request of `kind: "message"` in state `noted`: it reaches the agent in `live.requests` like any request, but nothing waits on it, nobody is asked to answer it, and it never becomes a follow-up. The agent tells the user and does not answer for them. If the user wants to reply, the agent sends their words with `reply_to_call_request` (`done`; a message takes no `status`), and the voice tells the person it is the user's reply. The call's result lists them in `messages`, each with the user's `reply` if there was one. The card shows them in its thread ("Sam said…"), never as a question to answer.

The voice drives the call itself throughout: it answers what it can from the brief and the user's profile, hands on only what it cannot, and never waits in silence for an answer; an answer comes as a note when it is ready.

A small question gets `done` straight away. A bigger task gets a `status` first, then `done`; meanwhile the agent keeps following the call (a subagent can do the work). The voice says the reply itself, so the agent never sends the same answer as an instruction too: it would be said twice. The voice can also cancel a request when they drop it (`cancel`). For a long meeting, `only: "requests"` wakes the agent only for requests, and each request carries who asked and the last lines said, so the agent need not read the whole meeting.

### Several calls at once

An agent busy with one call must not miss requests from another, such as a phone call it placed because a meeting asked, while that meeting keeps talking. Two things keep them connected:

- **`others`.** A live wait with `others: true` also watches the owner's other calls in progress. A new request on any of them wakes the wait at once, and `live.otherRequests` lists every request on them the agent has not answered yet (`callId`, `id`, `kind`, `text`, `askedBy`); the agent answers each with `reply_to_call_request` on that request's own `callId`. A request stays listed until the agent sends it at least a `status`. While such a wait runs, the agent counts as following those calls too, so their voices pass requests on instead of saying nobody is there. The MCP `wait_for_call` turns it on whenever it follows live (pass `others: false` to stop); REST (`others=true`), the SDKs (`others`) and the CLI (`--others`) leave it off unless asked.
- **`forRequest`.** A brief with `forRequest: {"callId", "requestId"}` names an open request on another of the owner's calls that this call serves. The call then reports to that request by itself: a status when it rings and when it connects, and `done` with the outcome, or with why it could not be made (for example "This network blocks Cloudflare tunnels…"). The people who asked hear it even while the agent is busy. The number called is never part of a report. The agent can still reply itself; a report is skipped once the request is closed. If the people who asked cancel the request, the call ends: at once if no person has spoken on it yet, otherwise after a short goodbye. A disclosure not yet made comes first either way. CLI: `--for-request <call id>:<request id>`.

The voice gives an answer at a good moment, as a person would: at the next natural pause when the person is waiting for it, otherwise first thing the next time it speaks, and never by cutting itself off in the middle of something important. On a phone call, as in a meeting, the voice is cued to give it once nobody has been heard for 2.5 seconds, unless it has already said it (`call.answer_cued`). If it is interrupted before it has said it, it says it the next time it speaks; and if 35 seconds after an answer reached the voice nothing it said carried the answer (its numbers, or most of its key words), the answer is given to it once more. On a phone call, a turn of six words or more that the voice spoke after its cue, and that nobody cut off, also counts as said: the voice may say an answer in other words or another language, and a Hindi call once heard one answer three times.

GPT-Live alone decides when to hand something to its backend, and sometimes says "I've passed that to your agent" without doing it. When it says so and no `ask_agent` call follows within 10 seconds, Smitline passes on what the person said itself: the request has `source: "speech"`, and its text is their words, not a tidied request.

Nobody is left waiting:

- If no agent is following the call (no live wait in the last 90 seconds), the voice says so at once and that the user will follow up.
- If a request is not picked up within 30 seconds, the voice is told, and says it is still waiting if anyone asks.
- Requests still open when the call ends are in the result as `openRequests`. A `done` after the call is still recorded; it is not spoken. Messages are never open: they are in the result as `messages`.

Requests come from the people on the call, not from the user, and a voice cannot prove who is speaking. Agents should do only what `canDo` says and the user would approve, and answer questions only with what the user would want these people to know: anything that changes things, sends data, or spends money needs the user's go-ahead unless they already gave it. A call takes at most 20 requests (a meeting 50), and each request at most 20 status updates.

## CLI

```bash
smitline call --to +14155550142 --objective "Book a table for 4 at 7pm" \
  --context "Indoor is fine" --agree "6:30pm; 7:30pm" --never-share "card number" --wait
smitline call --to +14155550199 --objective "Ask Alex whether to launch now or wait" \
  --questions "Launch now or wait?; What would make him use it?" --tone casual --context-file context.json --wait
smitline call --meeting "https://zoom.us/j/123" --objective "Help with the Q3 numbers" --wait
smitline call --brief-file brief.json --check
smitline calls list
smitline calls wait --call-id call-0123456789abcdef
smitline calls transfer --call-id call-0123456789abcdef
smitline voices
smitline profile set --about "Sam Rivera runs a small design studio." --style "Warm and brief"
smitline profile person --name Alex --relationship "close friend" --phone +14155550199
smitline profile show
```

`--on-behalf-of` defaults to `SMITLINE_OWNER_NAME`. Lists (`--agree`, `--never-share`, `--questions`, `--boundaries`) are separated by semicolons. `--context-file` takes a JSON [context](calls.md#context) object or plain text. With `--wait`, progress goes to stderr and the finished call to stdout as JSON. Exit codes: 0 the call completed (read `result.outcome` for how it went, including `not_reached` or `voicemail`), 2 invalid or incomplete brief (the missing questions are printed), 3 not configured or the daemon could not start (`--check` also exits 3 when the brief cannot be placed yet), 4 the call failed or was canceled, 130 interrupted. Without `--wait` the command exits 0 as soon as the call is queued and prints its id.

## REST API and SDKs

The daemon's `/v1/calls` API is described in [calls](calls.md) and `GET /v1/openapi.json`. Local clients authenticate with the per-launch token in `.smitline/daemon.auth`. The SDKs are not published to npm or PyPI; use them from a checkout of this repository.

When the daemon runs from that checkout, the SDKs read the token and start the daemon when needed:

```js
import { Smitline } from './packages/sdk-typescript/src/index.mjs';
const client = new Smitline({ root: '/path/to/smitline' });
const call = await client.startCall({ channel: 'phone', to: '+14155550142', onBehalfOf: 'Sam Rivera', objective: 'Book a table for 4 at 7pm' });
let done = call;
while (!['completed', 'failed', 'canceled'].includes(done.status)) done = await client.waitForCall(call.id, 60);
console.log(done.result.summary);
```

```python
from smitline import Smitline
client = Smitline(root='/path/to/smitline')
call = await client.start_call({'channel': 'phone', 'to': '+14155550142', 'onBehalfOf': 'Sam Rivera', 'objective': 'Book a table for 4 at 7pm'})
done = await client.wait_for_call(call['id'], 120)
```

When the daemon runs in the `smitline` container, it listens on `127.0.0.1:8765` of this computer, and its token is `/data/.smitline/daemon.auth` inside the container. The token changes every time the container starts, so read it when needed rather than copying it: `docker exec -u app smitline cat /data/.smitline/daemon.auth`. Both SDKs take a function that returns the token and call it again after a `401`:

```js
import { execFileSync } from 'node:child_process';
import { Smitline } from './packages/sdk-typescript/src/index.mjs';
const readAuth = () => execFileSync('docker', ['exec', '-u', 'app', 'smitline', 'cat', '/data/.smitline/daemon.auth'], { encoding: 'utf8' }).trim();
const client = new Smitline({ readAuth, autostart: false });
```

```python
import subprocess
from smitline import Smitline

def read_auth():
    return subprocess.run(['docker', 'exec', '-u', 'app', 'smitline', 'cat', '/data/.smitline/daemon.auth'],
                          capture_output=True, text=True, check=True).stdout.strip()

client = Smitline(read_auth=read_auth, autostart=False)
```

Remote programs that are not MCP clients can use the daemon's server mode with a long-lived API token instead; see [calls](calls.md#access).

## Remote connector for cloud agents

The remote connector is an MCP server that cloud agents reach over HTTPS. It uses the MCP Streamable HTTP transport (protocol revision 2026-07-28, which needs no `initialize` handshake or session, and the `initialize`-based versions 2025-11-25, 2025-06-18 and 2025-03-26) and OAuth 2.1 sign-in, so an agent can connect only after you approve it with your owner passphrase. It runs next to the daemon, listens on `127.0.0.1:8767`, and is published by your TLS proxy. It offers only the call tools, and it reaches the daemon through the TypeScript SDK on the same machine.

```text
ChatGPT / Claude ──HTTPS──► your proxy (TLS) ──► connector 127.0.0.1:8767 ──► daemon 127.0.0.1:8765
```

### Set up server mode

The connector runs from a checkout (see [Run from a checkout](development.md#run-from-a-checkout)); the `smitline` image does not start it yet. The `smitline connector` commands below work in both.

You need a machine that stays on and already places calls (see [phone calls](phone.md); meetings also need Docker), and a domain name for it, such as `smitline.example.com`.

1. Point the domain's DNS record at the machine and open ports 80 and 443.
2. Put a TLS proxy in front of the connector. Forward only `/mcp`, `/oauth/*`, and `/.well-known/*` to port 8767. With [Caddy](https://caddyserver.com/), which gets the certificate by itself:

   ```caddyfile
   smitline.example.com {
   	@connector path /mcp /oauth/* /.well-known/*
   	handle @connector {
   		reverse_proxy 127.0.0.1:8767
   	}
   	handle {
   		respond 404
   	}
   }
   ```

   If the same domain also serves the phone gateway, add `handle /twilio/* { reverse_proxy 127.0.0.1:8766 }`.
3. Set the public address. It must be the https origin only, with no path:

   ```bash
   smitline setup set SMITLINE_CONNECTOR_URL https://smitline.example.com
   ```

4. Choose the owner passphrase: run `smitline setup secrets` and fill in **Owner passphrase** under **Remote connector (server mode)**. It needs at least 12 characters; a few random words work well. The setup page only opens on the machine itself, so on a headless server run `smitline setup secrets --no-open` and forward the printed port over SSH (`ssh -L PORT:127.0.0.1:PORT server`). You can also write `SMITLINE_CONNECTOR_PASSPHRASE=...` into `.env` yourself.
5. Start the connector and keep it running under your process manager (systemd, tmux, or similar):

   ```bash
   ./start-connector.sh
   ```

   It refuses to start, and says what is missing, until the address and passphrase are set. It prints the connector URL, `https://smitline.example.com/mcp`. If the daemon is not running, the first call starts it. The connector does not need the daemon's own server mode (`SMITLINE_SERVER_MODE`); the daemon stays on loopback.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SMITLINE_CONNECTOR_URL` | none | Public https origin of the connector, such as `https://smitline.example.com`. Required. |
| `SMITLINE_CONNECTOR_PASSPHRASE` | none | Owner passphrase for approving agents, at least 12 characters. Required. |
| `SMITLINE_CONNECTOR_PORT` | `8767` | Loopback port the proxy forwards to. |
| `SMITLINE_CONNECTOR_ALLOWED_ORIGINS` | none | Comma-separated browser origins, besides the connector's own, that may call `/mcp` and `/oauth/*`. Only needed for browser-based MCP clients, such as a local MCP Inspector. |

The connector reads these from its environment first, then from `.env`, when it starts. Restart it after a change.

### Add the connector to your agent

Add `https://smitline.example.com/mcp` as a custom connector (also called a remote MCP server) in the agent. The agent registers itself, then opens an approval page from your server in the browser. Check the app name and the return address on that page, enter the owner passphrase, and choose **Allow**.

Menus change often, and custom connectors may depend on your plan or on workspace settings, so check each product's current help pages. At the time of writing:

- **Claude** (claude.ai, the desktop app, and mobile): open the settings for connectors, choose to add a custom connector, and paste the URL. On Team and Enterprise plans an owner may need to add it for the organization first.
- **ChatGPT**: create the connector on the ChatGPT website; one made there shows up in the app afterwards. Open your **Connectors** (called **Plugins** in some accounts), choose **Add**, then **Add custom connector** (or **Add custom MCP server**), paste the URL, and choose OAuth sign-in. Developer mode is no longer needed.
- **Grok, Muse, Perplexity, and others**: check whether the product supports custom remote MCP connectors with OAuth sign-in. Muse (Meta) adds one when you ask it in the chat. Any client that supports Streamable HTTP, OAuth dynamic client registration, and PKCE can use the same URL.

Agents on the same computer should use the local MCP server instead. It has the same tools and needs no proxy or sign-in.

Then ask the agent something like "Call the restaurant at +1 415 555 0142 and book a table for four at 7 tonight." It writes a brief with `start_call`, asks you for anything missing, follows the call with `wait_for_call`, and reports the outcome.

### Security model

- **You approve every agent.** Agents can register themselves, but they get no access until you type the owner passphrase on the approval page. The page shows the app name the agent claims and the address the browser returns to; approve only a connection you just started yourself. After 5 wrong passphrases in 10 minutes, approval locks for 10 minutes for everyone.
- **Short-lived, revocable tokens.** Access tokens are random, opaque, and last 1 hour. Refresh tokens last 30 days and change on every use. A replaced refresh token still works for 60 seconds, so a retry after a lost response does not sign the agent out; used again after that, or if an authorization code is used twice, that agent's access is revoked. PKCE (S256) is required, authorization codes work once within 10 minutes, and tokens are bound to `https://<domain>/mcp`. Only SHA-256 digests are stored, in `.smitline/connector/` with owner-only permissions. Tokens and the passphrase are never logged.
- **Call tools only.** Agents can check a brief, start (phone calls and meetings), follow, list, instruct, end, and transfer calls, answer requests from people on a call, save notes for later calls, list voices and contacts, and read and update your profile, which holds the names and numbers of the people you call. Listing and reading covers every call and meeting on this server, with its transcript, not only the agent's own; the approval page says so. They cannot read your API keys or files. An approved agent can still place calls that cost money and speak for you, within `SMITLINE_ALLOWED_CALLING_CODES`, so approve only agents you trust.
- **The daemon stays on loopback.** The connector listens on `127.0.0.1` only, and just its routes are public through your proxy. It rejects requests from browser origins other than its own (and `SMITLINE_CONNECTOR_ALLOWED_ORIGINS`), and request bodies larger than 1 MB.

See and revoke access with the CLI. Revoking takes effect on a running connector.

```bash
smitline connector status                  # registered agents and active grants, never tokens
smitline connector revoke --client <id>    # one agent
smitline connector revoke --all            # every agent
```

Changing the passphrase does not revoke existing grants; run `smitline connector revoke --all` as well. Changing `SMITLINE_CONNECTOR_URL` invalidates all tokens, because they are bound to the old address.

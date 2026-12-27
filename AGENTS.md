# Contributing (humans and coding agents)

Read these before proposing product, architecture, or runtime changes:

| Document | Purpose |
| --- | --- |
| [README.md](README.md) | What Smitline does, how to get started, safety, limitations |
| [docs/development.md](docs/development.md) | Surfaces, project layout, running from a checkout, tests |
| [docs/security.md](docs/security.md) | Security model, data and privacy |
| [docs/meetings.md](docs/meetings.md) | Joining meetings, the meetings console, local interfaces |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Common problems and fixes |
| [docs/product-vision-and-progress.md](docs/product-vision-and-progress.md) | Canonical product brief, settled decisions, progress ledger |
| [docs/architecture.md](docs/architecture.md) | Runtime layout, sequences, retention and deletion |
| [docs/calls.md](docs/calls.md) | Call API: briefs, lifecycle, results, costs, delivery, hooks, server mode |
| [docs/phone.md](docs/phone.md) | Phone calls through SignalWire or Twilio and GPT-Live: setup, gateway, tunnel, settings |
| [docs/agents.md](docs/agents.md) | Connecting agents: local MCP, CLI, REST/SDKs, and the remote connector for cloud agents |
| [SETUP.md](SETUP.md) | Agent-driven setup that users start by pasting one prompt |
| [docs/capabilities.md](docs/capabilities.md) | Meeting platform capability matrix |
| [docs/meeting-adapters.md](docs/meeting-adapters.md) | Zoom, Teams, and Meet adapter behavior |
| [docs/control-panel.md](docs/control-panel.md) | Local console: Meetings, Calls, Contacts, and Account |
| [docs/product-roadmap.md](docs/product-roadmap.md) | Near-term milestones |
| [docs/releasing.md](docs/releasing.md) | Releasing a version, step by step; only maintainers release, and agents check before they do |

Agent skills for setup and for placing calls live under [`.agents/skills/`](.agents/skills/).

## Invariants

- **GPT-Live is the only voice.** Nothing else listens or speaks in a call or meeting.
- **Brief in, result out.** Phone calls and meetings start through the calls API and return the same result shape.
- **Fail closed** on unknown fields, unsupported meeting links, incomplete briefs, and missing configuration.
- **Local-first:** loopback daemon, gitignored secrets, transcripts, call records, profiles, and context.
- **Disclose.** Phone calls say they are an AI acting for the named person in their opening: the person, the reason, then that it is their AI assistant, in one turn. A disclosure that was missed is said before the goodbye at the latest. Meetings show it in their name and their camera tile's caption for as long as they are there; `SMITLINE_MEETING_INTRO=1` adds one spoken hello at the first pause, never over anyone.
- **Prompts state general behavior.** Never add wording to fix one or two example calls. When a call goes wrong, first look for missing context or an instruction that caused it, then generalize or remove text. Tests check the general behavior, not the incident.
- **Preserve** existing Zoom/Teams/Meet admission, audio, mute, transcript, handoff, and console behavior unless a change explicitly replaces it.

## Tests

```bash
docker compose -f compose.meeting.yaml build meeting-agent
docker run --rm \
  --entrypoint /app/.venv/bin/python \
  -v "$PWD/meeting-runtime:/meeting-runtime:ro" \
  -v "$PWD/joinly:/opt/joinly:ro" \
  smitline-meeting:local \
  -m unittest discover -s /meeting-runtime -p 'test_*.py'

npm test
cd packages/sdk-python && python3 -m unittest discover -s tests
```

Do not commit `.env`, `.smitline/`, recordings, browser profiles, credentials, or other gitignored runtime state.

Do not change version numbers, tag, or publish a release unless you work for a maintainer who asked for it: follow [docs/releasing.md](docs/releasing.md).

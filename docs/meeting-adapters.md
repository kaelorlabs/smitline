# Meeting adapters

Smitline runs Zoom, Microsoft Teams, and Google Meet through a shared browser/audio runtime in one Docker container, from the `ghcr.io/kaelorlabs/smitline-meeting` image (built as `smitline-meeting:local` from a checkout). Daily rooms run in the same container without the browser ([below](#daily-rooms)). An agent joins with `start_call` on the `meeting` channel and the invite URL as `to` (see [calls](calls.md)); you can also paste the invitation into the console. Platform detection is automatic. Government Teams is not enabled.

## Operation

The steps below use the console. When an agent starts the meeting, steps 1 and 2 happen through the calls API, and the rest is the same.

1. Open http://127.0.0.1:8095 (from a checkout, run `./start-control-panel.sh` first).
2. Paste an HTTPS Zoom, Teams commercial, Teams Free, or Google Meet (`https://meet.google.com/xxx-yyyy-zzz`) meeting URL.
3. For Teams or Meet meetings that require an account, choose **Connect Microsoft account** or **Connect Google account**, then **Open meeting view**. Complete sign-in yourself on the official page. Once the console reports account connected, stop the account browser. Browser profiles are stored locally: in `/data/meetings/profiles` in the `smitline` volume, or in the ignored `meeting-runtime/profiles/` directory of a checkout.
4. Start Smitline. The adapter tries an isolated guest browser first and retries with the connected profile only when guest access is explicitly denied. Tenant or host policy may still refuse admission.
5. Admit the participant. It connects computer audio and starts listening continuously.
6. The adapter opens the platform microphone once and keeps the audio connection stable. The virtual microphone transmits silence while Smitline listens and immediately transports speech when GPT-Live chooses to respond.
7. Once its microphone is open, Smitline listens. Its name ("Smitline AI") and its tile's caption say it is an AI; `docker exec smitline smitline setup set SMITLINE_MEETING_INTRO 1` (from a checkout: `smitline setup set ...`) adds a short spoken hello at the first pause. `SMITLINE_MEETING_VOICE` picks the GPT-Live voice, else `SMITLINE_VOICE`, unless the brief names one.
8. GPT-Live owns conversational turn-taking, including pauses, backchannels, and interruptions. The local runtime does not classify participant speech or impose an additional silence delay.
9. A host or participant mute is authoritative; Smitline does not reopen the platform microphone on its own. In Zoom it accepts the host's explicit "Ask to unmute" request.
10. Asked in the meeting to mute, Smitline presses the platform's mute itself (`mute()`, then `get_microphone_state()` to confirm), and presses unmute when asked to, or to answer someone who speaks to it. It undoes only a mute of its own: `participation.py` keeps the two apart (`self_muted`, `/health`'s `microphoneMutedBy`).
11. Stop Smitline to finalize its local transcript. To remove a Microsoft or Google session, stop the browser and choose **Disconnect**. This removes the local profile; it does not revoke the account's sessions on other devices.

A connected profile marker means a signed-in account menu was seen. Google or Microsoft can expire that session. If fallback asks for sign-in again, reconnect through the console. One profile and one meeting/account browser can run at a time. Signed-in participation can display the account's name rather than the configured guest name.

## Voice context and usage

The runtime keeps **one continuous `gpt-live-1.1` session** from admission to shutdown, preserving the original audio conversation within the model's context limits. Its live instructions default to silence and permit a response only for a direct address, an explicit question or task, or an important factual correction that can be established. Questions that need careful reasoning or precise facts go to a backend model through Responses delegation (`SMITLINE_MEETING_BACKEND_MODEL`, default `gpt-5.6-terra`; `SMITLINE_MEETING_WEB_SEARCH=1` adds OpenAI web search). The backend gets the meeting context and guidance.

**Quiet participation is not zero API usage.** Live has no Realtime `create_response: false` control. Prompted selectivity reduces unnecessary responses but does not guarantee that the service never generates one. A backend answer already requested can arrive after the conversation has moved on.

The health record exposes `generated_audio_bytes`, `discarded_audio_bytes`, and `output_bytes`. These measure application audio handling, not a billing estimate. `usage_seconds` is the provider's cumulative Live usage. No transcription-only replacement or voice model switch is implemented.

Reference: https://developers.openai.com/api/reference/resources/live/primary-websocket

## Adapter contract

`MeetingPlatformAdapter` owns joining, admission/authentication states, audio connection, microphone controls, chat, leave, termination detection, and capabilities. `adapters.REGISTRY` maps recognized platforms to implementations; `meeting_urls` validates URLs before opening them. Zoom-specific DOM interactions remain in its adapter/helpers. Teams and Google Meet reuse Joinly controllers for chat and leave, with explicit admission and microphone checks in Smitline. Signed-in fallback is declared on the adapter (`signed_in_profile`); the join path does not branch on platform id.

`leave()` raises unless the page then shows the agent is out, and returns at once when it is out already. Zoom brings its hidden toolbar back, clicks **Leave**, then **Leave Meeting** in the confirmation; Google Meet answers a host's question with **Just leave the call**. Nothing ever ends the meeting for everyone. The runtime leaves once, through `adapters_base.leave_meeting`, before the voice session closes: it gives the platform 8 seconds, records `left` or `leave_failed` with the reason, and after a failure unloads the meeting page before the browser closes. A killed browser looks like a dropped connection, and Zoom then keeps a frozen tile for minutes.

The bridge (`meeting-runtime/bridge.py`) owns the GPT-Live connection, Responses delegation, virtual devices, transcripts, and the selective participation prompt. Platform mute controls establish the audio connection and respect an external mute; `accept_unmute_request` lets an adapter follow a host's explicit request to unmute (Zoom only today). A separate virtual gate transports model output without repeatedly clicking the meeting toolbar or interpreting meeting speech.

Adapters do not share a screen and do not read shared screens.

## Daily rooms

`daily_room.DailyRoom` is the one adapter without a browser. daily-python joins the room with a virtual microphone, speaker, and camera, and `bridge.main` skips PulseAudio, Xvfb, Chromium, and the viewer for it; the voice loop, transcript, and leaving are the same. It subscribes to microphones and screen-share audio only, so no remote video is ever decoded.

- **Hearing.** Every 20 ms it hands GPT-Live what daily-python's speaker has played, filled with silence. GPT-Live keeps time by its input, so the stream never stops, also in a room where every microphone is off (Daily then plays nothing). If the voice loop falls behind, the oldest audio goes first.
- **Speaking.** The voice is paced into daily-python's non-blocking microphone at most 40 ms ahead of real time. Between turns nothing is written, and Daily sends silence.
- **Camera.** `DailyCamera` draws the tile with Pillow: a presence pack's clips at the pack's frame rate, or the still mark at two frames a second, with the caption. `ClipPlayer` follows the browser camera's rules: the arrival plays once, and a one-shot clip is never cut short. A speaking clip's mouth follows `DailyMicrophone`'s voice (a `VoiceActivity`), and once the meeting has ended and the last clip has played, the frames stop and the room's camera turns off.
- **Waiting.** In an empty room it reports `waiting_for_admission` until someone else joins, for up to 10 minutes like a lobby, so the voice starts only when someone is there; `AloneWatch` then leaves as usual once they go. Hidden participants (Daily's recorders) don't count.
- **Mute.** A room owner turning Smitline's microphone off counts as a host mute. Asked to mute itself, Smitline turns its microphone input off and on again the same way, and that mute is its own.
- **Chat** goes to Daily Prebuilt's chat.
- **Ending.** A room that expires or ejects Smitline ends the meeting. Leaving takes Smitline out of the room before its camera and microphone stop.

`daily_rooms.py` makes and removes rooms through Daily's REST API with `SMITLINE_DAILY_API_KEY`; joining a room needs no key.

## Troubleshooting

- **Smitline never speaks in Zoom, and `microphoneState` is `blocked`.** The host has turned off "Allow participants to unmute themselves", so the one unmute at session start failed. The host can click **Ask to unmute** on Smitline's video tile (or in the participant list); the Zoom adapter accepts "The host would like you to unmute" and arms its microphone. It then stays unmuted between replies, so the host asks only once unless they mute it again.
- **A host muted Smitline.** It stays muted (`microphoneMutedBy` is `host`). Unmute it from the meeting UI, or in Zoom click **Ask to unmute** again. Asking Smitline to unmute does not open a host's mute.
- **Smitline muted itself.** Someone asked it to (`microphoneMutedBy` is `self`, and the archive has `microphone_muted` with `by: self`). Ask it to unmute, or ask it something: it unmutes to answer.

## Verification

Run `node --test control-panel/*.test.mjs` and the runtime unittest suite inside the meeting image built from a checkout (the command is in [AGENTS.md](../AGENTS.md#tests)). Browser fixtures use that image's Chromium with no meeting accounts or API credentials. They verify URL rejection, lobby versus admission, account requirements, and individual microphone controls. Participation tests verify model-audio transport, stable microphone connection, blocked microphones, and external mute handling.

See [capabilities](capabilities.md) for the adapter matrix and [architecture](architecture.md#guest-then-signed-in-fallback) for the guest-then-signed-in sequence. Live Zoom/Teams/Meet calls remain necessary to validate actual tenant admission, signed-in fallback, two-way audio, chat submission, and restart. Browser fixture tests alone do not establish production compatibility.

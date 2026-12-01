# Connection Reliability

These mechanisms keep entities available and commands working through token expiry and brief disconnections.

## Pre-emptive token refresh (Fix A — `NanitCamera._token_refresh_loop`)

Nanit access tokens expire after 3600s (1 hour). Instead of waiting for the server to close the WebSocket, a background task in `NanitCamera` calculates the time remaining until token expiry and refreshes the token itself about 5 minutes before (`async_get_access_token(min_ttl=360)`), then forces one reconnect so the new socket carries the fresh token. Refreshing first matters: the reconnect's own token fetch (min_ttl=60) would reuse the old token. The loop sleeps `max(expires_in - 300, 60)` seconds and skips the reconnect while more than 330 s are left, so a token another path already refreshed causes no reconnect. A failed refresh is retried about 2 minutes later while the old token is still valid. This avoids the server closing the socket at token expiry. The loop runs for as long as the camera is started: an inline reconnect stops it during the connect and starts it again whether the connect worked or not.

## Availability grace period (Fix B — `NanitPushCoordinator`)

When the WebSocket disconnects, the coordinator does NOT immediately mark entities as unavailable. Instead, it starts a 30-second timer (`_AVAILABILITY_GRACE_SECONDS`). If the connection recovers within the grace period (which it should in 2-4 seconds), the timer is cancelled and entities were never marked unavailable. Only if the grace period expires with no reconnection does `connected` flip to `False`.

The 2-4 second recovery holds for a socket that was up for at least 30 seconds, and for the Fix A reconnect, which always goes out at once. A socket that drops within 30 seconds of opening waits out a growing backoff (up to 60 seconds) before the next try, so a relay that accepts and then closes at once can't drive a tight reconnect loop. Each camera handshake is bounded to 15 seconds.

## Command wait-for-connection (Fix C — `NanitCamera._connected_event`)

An `asyncio.Event` tracks the connection state. When a command (`_send_request`) is called while the transport is disconnected, it waits up to 15 seconds for the event to be set (indicating reconnection completed). If reconnection happens within the window, the command proceeds normally. If the timeout expires, it falls through to the existing inline reconnect + retry logic. A request that fails because the socket dropped while the transport's own reconnect loop is running waits up to 15 seconds for that loop the same way instead of connecting inline, so the loop's backoff holds when a peer accepts each socket and drops it.

## Session health check (`NanitCamera._health_check_loop`)

Every 270 s `NanitCamera` sends the camera a lightweight `GET_STATUS`. A dead session is found by the checks below and reconnected before a user's command needs it. A tick also restarts the transport's reconnect loop if the socket is down and nothing is driving recovery (for example after a failed inline reconnect), and finishes a session re-init that failed while the socket stayed up.

## Reconnect before a send on an idle socket (`NanitCamera._send_request`)

If nothing arrived on the socket for more than 300 s (`_STALE_CONNECTION_THRESHOLD`), the server side has probably dropped the session, so a command reconnects first and goes out on the fresh socket. A send that fails, or a request lost to a drop, reconnects and retries once.

## In-flight requests fail on reconnect (#182)

When the transport reports `CONNECTING`, `DISCONNECTED` or `RECONNECTING`, every request still waiting for an answer fails at once with `NanitTransportError`, instead of waiting out its 10 s timeout on a socket that is gone. `CONNECTING` is reported only after the old socket is closed, so this covers an inline reconnect too. The caller then retries once as above.

## Cloud poll retries (#180, `coordinator._async_fetch_with_retries`)

The cloud events, network and care log polls retry a failed request after 5 s and again after 10 s before they mark their sensors unavailable. Nanit's REST API answers a single request with HTTP 5xx or times out several times a day, and a retry seconds later usually works. For the care log poll, a refusal (HTTP 403), a slow-down (HTTP 429) or an answer that is too large ends the poll at once. The cloud events and network polls retry a 403 or 429 like any other failed request. Setup gets no retries, so it still fails fast.

## Summary

**Together**: A prevents most disconnects. B hides the brief ones that do happen. C, the idle check and the in-flight failure make commands survive them. The health check keeps the session warm, and the poll retries keep the cloud sensors available through single failed requests.

## Sound & Light Machine

The S&L transport (`custom_components/nanit/aionanit_sl/`) was ported from
[nanit-sound-light](https://github.com/com6056/nanit-sound-light), where each
behavior was reverse-engineered from the official app and validated against a
real speaker. Its reliability model is deliberately different from the camera
path, because the speaker reacts badly to patterns that are fine for the
camera:

- **One request in flight, await-ack, never re-send.** Every request carries
  a unique id and the sender waits (10s) for the matching response before the
  next send. A slow ack means the device is busy, not gone. Re-sending piles
  duplicate commands onto it until it stops responding for ~30 seconds, so a
  slow ack is accepted optimistically and never retried (the official app
  never retries either). Only a socket drop or an explicit non-2xx rejection
  fails a command, which rolls back the optimistic entity state.
- **Backend readiness gate.** On a fresh relay connect, the device's first
  frame reports whether the physical speaker is attached behind the relay.
  Nothing is sent until it is, because commands into a detached relay only
  stall. Attachment is sticky: the speaker emits bare or Disconnected backend
  frames periodically while fully usable, and those must not detach it. Only
  a socket drop does.
- **Command coalescing and the pin window.** Commands arriving within 150ms
  merge into one combined `Settings` write, so a scene touching power, sound,
  volume, and light sends one message instead of four racing ones. Commanded
  fields are pinned for up to 30s so the device's lagging state reports can't
  flip a just-issued value back. A pin releases as soon as the device
  confirms the value. Combined writes go out one at a time in the order they
  were queued, so a newer one can't overtake an older one while a socket
  reconnects. Commands made while one is in flight join the next write.
- **Dual sockets, prefer local.** The cloud relay and a direct LAN socket
  (mDNS-discovered address, trust-all TLS on port 442, per-speaker device
  token auth) can both be open at once. Sends prefer local. Reconnects use
  the app's own backoff schedules (remote 0/2/5/7s, local 0/3/10/60/90s), and
  a transport whose handshake keeps getting auth-rejected backs off to a long
  quiet interval so a wedged speaker can't flood the log.
- **The speaker accepts only ONE local client at a time** (verified on real
  hardware, firmware 1.3.1: a second client's local handshake gets HTTP 403
  even with a freshly minted device token, and connects the moment the first
  client releases the socket). A second HA instance, or another integration
  holding the local socket, therefore runs on the cloud relay. The transport
  keeps retrying with backoff and takes the local slot automatically when it
  frees. This also means a persistent local 403 does not necessarily mean the
  speaker is wedged: something else may simply own the slot.
- **Keepalive is WebSocket protocol ping (~20s) only.** The speaker has no
  app-level keepalive frame. Do not add one (the camera's 25s keepalive
  message is a camera-only pattern).
- **Availability** requires a live socket AND attachment, debounced by the
  coordinator's 30-second grace period (the same pattern as Fix B above).

## Related files

- `packages/aionanit/aionanit/camera.py` — `_token_refresh_loop`, `_connected_event`, `_send_request`
- `packages/aionanit/aionanit/ws/transport.py` — `WsTransport` reconnect loop
- `custom_components/nanit/coordinator.py` — `NanitPushCoordinator` availability grace period, `NanitSoundLightCoordinator` grace period
- `custom_components/nanit/aionanit_sl/transport.py` (S&L sockets, transaction model, readiness gate, backoff)
- `custom_components/nanit/aionanit_sl/sound_light.py` (S&L command coalescing, pin window, optimistic rollback)

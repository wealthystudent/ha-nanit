# Testing

How every PR is verified (`just verify`, the live test each area needs, and
what CI checks) is in [docs/VERIFYING.md](../docs/VERIFYING.md). This page
covers the test suites and the dev instance.

## Layout

| Path | Covers |
|------|--------|
| `tests/unit/` | Integration tests (config flow, setup/migration, hub, entities, card registration, S&L, network recovery), plus `tools/release_notes.py`. Snapshots in `snapshots/`. 80% coverage gate. |
| `packages/aionanit/tests/` | aionanit library tests (auth, REST, protocol, transport, camera). Run without Home Assistant installed in CI. |
| `tests/e2e/` | Home Assistant end to end against a simulated Nanit account with cameras and a Sound & Light Machine (see below). Runs in a few seconds. |
| `frontend/test/` | Lovelace card tests. They load the built `nanit-card.js` in happy-dom with a fake clock, fake Home Assistant elements and a fake player, and check what the card shows and which services it calls. Run with `node:test`. |

## Running tests (no hardware needed)

```bash
just test          # Integration tests with coverage
just test lib      # aionanit library tests
just test e2e      # Home Assistant against a simulated Nanit
just test all      # All three
just test lib -k transport   # Extra args go to pytest
just card test     # Rebuild the card, then run its tests
```

## End-to-end tests against a simulated Nanit

`tests/e2e/fake_nanit.py` plays api.nanit.com in process: the REST endpoints
setup and polling call (login with MFA, token refresh, `/babies`, messages,
calendar, speakers) and the camera relay WebSocket, which answers the
camera's protobuf requests from a `FakeCamera`'s state. A second server
plays remote.nanit.com, the relay the Sound & Light transport reaches with
the `websockets` library: a `FakeSpeaker` (`fake_speaker.py`) there speaks
`sound_light.proto`, sends the backend Connected frame, acks each request
with the speaker's state and pushes changes. The fixtures swap two things:
the aiohttp session the integration gets from Home Assistant, whose
resolver sends api.nanit.com to the fake, and `websockets.connect`, which
takes the transport's own relay URL and verifying TLS context and connects
to the speaker server instead. Both use TLS with a throwaway CA, so every
URL, header and frame goes through production code.

What is on the account comes from the `account` fixture: one camera. A test
module overrides it for other accounts, such as `test_sound_light.py` (the
camera and a speaker paired with the same baby) and `test_two_cameras.py`.
`nanit_entry` adds the account through the config flow (password, then MFA)
and waits for setup. A test then acts on either side and checks the other:

- `fake_nanit.push_sensors(...)`, `push_settings(...)`: frames from the camera.
- `camera.received`, `camera.requests(RequestType.PUT_CONTROL)`: what HA sent.
- `fake_nanit.drop_relay(uid)`, `camera.online = False`: relay drops and
  outages; `camera.refused` counts the connections turned away meanwhile.
- `camera.echo = False`: PUT answers without the new state, as some
  firmware sends them.
- `fake_nanit.push_raw(uid, frame)`: any BINARY frame, such as a malformed one.
- `speaker.commands()`: the Settings writes HA sent the speaker;
  `fake_nanit.push_speaker_settings(...)`: a change from the speaker's app.
- `speaker.hold_acks = True`, then `fake_nanit.release_speaker_acks(uid)`: a
  busy speaker that acks late. `speaker.ack` picks what a Settings ack
  carries (the whole state, the request's fields or nothing), and
  `speaker.reject_next = 500` refuses the next write.
- `fake_nanit.push_speaker_backend(uid, status)`: the bare or Disconnected
  backend frames a working speaker sends; `speaker.attached = False`, then
  `fake_nanit.attach_speaker(uid)`: a relay that has no device behind it yet.
- The `aionanit_sl` rules in AGENTS.md are tested this way from the outside:
  one command in flight, no re-send on a slow ack, combined Settings writes,
  light on with explicit hue and saturation, and the readiness gate that
  waits for Connected and stays open after it.
- `advance(hass, timedelta(...))` (in `helpers.py`, with the account's ids)
  runs every asyncio timer due in that time without real sleeps: reconnect
  backoff, the availability grace period and polls, but also aionanit's
  keepalive and aiohttp's own timers. It does not move `time.time()`,
  `loop.time()` or `time.monotonic()`, so it can't age a token
  (`TokenManager` uses the monotonic clock); an expiry test needs another tool.

A test fails on any request the fake does not serve and on any error logged,
so a new endpoint, a new request type or an entity that raises is noticed.
The fake also refuses what the real API refuses and fails the test for it: a
main API request without `nanit-api-version` or the mobile User-Agent, a
baby not on the account, a calendar range that is not whole seconds. A
request production makes today that the API would refuse is listed in
`KNOWN_REFUSED` in `conftest.py` until it is fixed.
To cover a new endpoint or request type, add it to `FakeNanit`,
`FakeCamera.answer` or `FakeSpeaker.answer` with the shape the real API
returns.

The speaker's LAN socket stays unused: Home Assistant's zeroconf is phcc's
mock with nothing on it, so `sl_discovery` browses, finds no address and the
transport stays on the relay. A device token fetch or a connect to any other
address than the relay would fail the test. Two waits that only cost real
time against a simulation are shortened: the mDNS browse interval, and the
interval at which setup looks for the speaker's first state.

The real network stays out of reach even though the fixtures use
`socket_enabled`: pytest-homeassistant-custom-component's guard still only
lets sockets connect to 127.0.0.1, fails DNS lookups, and its
`verify_cleanup` fails a test that tripped it. `block_nanit_network` only
adds a clearer message for a Nanit host.

First time setup: `just setup`

The integration tests run on the Home Assistant in `uv.lock`, through Home
Assistant's own `pytest-homeassistant`. CI also runs them on 2025.12.0, the
oldest version we support, with `pytest-homeassistant-custom-component`
(see `test-integration-min` in `.github/workflows/ci.yaml`), and on the
newest beta without blocking. Import the plugin's helpers from
`tests/unit/harness.py`, which works with either plugin.

A checkout set up before the move keeps the old plugin's directory after
`uv sync`: `.venv/lib/python3.14/site-packages/pytest_homeassistant_custom_component/`.
It holds a stale test TLS key and keeps the old import name working, so
delete it or run `uv sync --reinstall`.

The 2025.12 leg installs from `tests/requirements-ha-2025.12.txt`, pinned by
hash. To change it, edit `tests/requirements-ha-2025.12.in` and run the
command at the top of the `.txt`.

## Dev HA instance (Docker)

```bash
just dev           # Start → http://localhost:8123
just dev logs      # Follow logs
just dev restart   # Restart after code changes
just dev stop      # Stop
just dev reset     # Wipe all state for a fresh start
```

The entire `custom_components/` directory is mounted read-only — any custom component you put there is available in the dev HA. Edit source files normally, then `just dev restart`.

State lives in the `ha-config` Docker volume; `just dev reset` deletes it.

## Manual test guides

Step-by-step instructions for testing specific features with the dev HA instance:

| Guide | Feature |
|-------|---------|
| [docs/testing-multi-camera.md](../docs/testing-multi-camera.md) | Multi-camera support (simulated + real) |
| [docs/testing-care-logs.md](../docs/testing-care-logs.md) | Care Logs: sensors and calendar |

## Pre-release checklist

- [ ] `just check` passes
- [ ] Docker dev instance: add integration, all cameras appear
- [ ] Docker dev instance: options flow works (set/clear camera IP)
- [ ] Docker dev instance: restart HA → cameras reconnect
- [ ] Docker dev instance: remove + re-add integration → clean cycle

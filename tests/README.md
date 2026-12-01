# Testing

How every PR is verified (`just verify`, the live test each area needs, and
what CI checks) is in [docs/VERIFYING.md](../docs/VERIFYING.md). This page
covers the test suites and the dev instance.

## Layout

| Path | Covers |
|------|--------|
| `tests/unit/` | Integration tests (config flow, setup/migration, hub, entities, card registration, S&L, network recovery), plus `tools/release_notes.py`. Snapshots in `snapshots/`. 80% coverage gate. |
| `packages/aionanit/tests/` | aionanit library tests (auth, REST, protocol, transport, camera). Run without Home Assistant installed in CI. |

## Running tests (no hardware needed)

```bash
just test          # Integration tests with coverage
just test lib      # aionanit library tests
just test all      # Both
just test lib -k transport   # Extra args go to pytest
```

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

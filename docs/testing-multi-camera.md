# Testing: Multi-camera support

Step-by-step guide to verify that multiple cameras on one Nanit account work correctly.

**Related:** PR #12, Issue #9

---

## Part 1 — Run the unit tests

These test multi-camera logic without any hardware.

```bash
just test
```

Expected: everything passes. If anything fails, stop here and fix it first.

---

## Part 2 — Start the dev HA instance

```bash
just dev
```

Wait ~30 seconds for HA to boot, then open http://localhost:8123 in your browser.

If this is your first time, you'll go through the HA onboarding wizard (create user, pick location, etc.). This only happens once.

---

## Part 3 — Add the Nanit integration

1. Go to **Settings → Devices & Services**
2. Click **Add Integration** (bottom right)
3. Search for **Nanit**
4. Enter your Nanit **email** and **password**
5. Click **Submit**
6. If prompted, enter the **MFA code** sent to your phone
7. The integration is now added. Your camera should appear as a device.

**Verify:**
- [ ] Go to **Settings → Devices & Services → Nanit**: you see one device for the camera, plus one for each Sound & Light Machine on the account
- [ ] Click the device. You see: Temperature, Humidity, Illuminance (disabled), Night Light, Camera Power, Sound Machine, Restart camera, Camera, Connectivity (disabled), Motion, Sound, Notification, WiFi SSID, WiFi Signal Strength, WiFi Frequency, the eight care log sensors and the Care log calendar. The care log sensors are disabled when the account has no Care Logs from the last 7 days.

---

## Part 4 — Simulate a second camera

Since you only have one physical camera, you'll inject a fake second baby into the code. This makes the integration think there are two cameras on your account.

### 4.1 — Edit hub.py

Open `custom_components/nanit/hub.py` in your editor.

Find these lines in `async_setup` (around line 288):

```python
        fetch = await self._async_get_babies_fetch()
        babies = list(fetch.babies)
```

Add these two lines **directly below them** (`Baby` is already imported at the top of the file):

```python
        # --- DEV ONLY: remove before committing ---
        babies.append(Baby(uid="clone_baby", name="Clone Camera", camera_uid="clone_cam"))
```

Save the file.

### 4.2 — Restart HA

```bash
just dev restart
```

Setup can take up to a minute, while the clone's connection times out.

### 4.3 — Verify the clone fails on its own

1. Open http://localhost:8123
2. Go to **Settings → Devices & Services → Nanit**
3. You still see only your real camera's device (and one for each Sound & Light Machine). A camera that fails to start gets no device and no camera entities.
4. Go to **Settings → System → Repairs**. A **Nanit camera failed to connect** repair names Clone Camera.
5. Open the Nanit integration's **Entities** tab. Clone Camera's care log sensors ("Clone Camera last diaper change" and so on) and its "Clone Camera care log" calendar are there without a device. They should show unavailable, since Nanit doesn't know the baby.

- [ ] Only the real camera's device (and one for each Sound & Light Machine) is visible
- [ ] Real camera entities have live data
- [ ] The repair names Clone Camera
- [ ] Clone Camera's care log entities show unavailable

---

## Part 5 — The clone can't be brought up

This part used to point the clone at your real camera through the camera IP option. That option is gone, since current camera firmware rejects the integration on its local port (#176), so the clone never connects. Skip to Part 6 and run its checks against your real camera.

---

## Part 6 — Test isolation

Verify that the clone doesn't affect the real camera.

### 6.1 — Restart HA

```bash
just dev restart
```

- [ ] Real camera reconnects after restart and has live sensor data
- [ ] Clone Camera still has no device, and its repair is back

### 6.2 — Check the options flow skips cameras

1. Go to **Settings → Devices & Services → Nanit → Configure → Sound & Light IP address**
2. What opens depends on the account's Sound & Light Machines:
   - No machine at all: the **Add Sound & Light Machine by ID** form.
   - Only machines that aren't paired with a baby: the flow stops with "This account has no Sound & Light Machine paired with a baby".
   - One paired machine: the selector is skipped and that baby's IP form opens straight away.
   - More than one: only babies that have a machine are listed.

- [ ] Clone Camera never appears in the options flow

---

## Part 7 — Clean up

### 7.1 — Remove the dev hack

Open `custom_components/nanit/hub.py` and delete the two lines you added:

```python
        # --- DEV ONLY: remove before committing ---
        babies.append(Baby(uid="clone_baby", name="Clone Camera", camera_uid="clone_cam"))
```

Save the file.

### 7.2 — Restart and verify

```bash
just dev restart
```

1. Go to **Settings → Devices & Services → Nanit**
2. Only your real camera's device (and one for each Sound & Light Machine) remains

- [ ] Clone Camera's care log entities and its repair are gone
- [ ] Real camera still works normally

### 7.3 — Confirm no leftover changes

```bash
git diff custom_components/nanit/hub.py
```

This should show **no output** (file matches the committed version).

---

## Part 8 — Test remove and re-add

1. Go to **Settings → Devices & Services → Nanit**
2. Click the **three dots** menu → **Delete**
3. Confirm deletion
4. Verify the Nanit integration is gone from the list
5. Add it again (repeat Part 3)
6. Camera reappears with all entities

- [ ] Clean removal — no orphaned entities
- [ ] Clean re-add — everything works fresh

---

## Part 9 — Stop the dev instance

When you're done testing:

```bash
just dev stop
```

To wipe all state for a completely fresh test next time:

```bash
just dev reset
```

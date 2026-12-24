# Testing: Care Logs

Step-by-step guide to check the care log and sleep sensors, the calendar and the long-term statistics against the Nanit app, with the dev HA instance.

**Related:** PR #220, Issue #49

You need a Nanit account that can read Care Logs (an Owner or Admin account; no Insights plan is needed for care logs and naps logged by hand, but camera sleep needs one), some entries from the last few days, and a night the camera saw, ideally last night. Part 6 logs a test diaper change and a test nap in the Nanit app, Part 7 adds four test entries from Home Assistant, and both delete them again; nothing else changes your data.

---

## Part 1 — Run the unit tests

These test the care log code without an account.

```bash
just test all
```

Expected: everything passes. The care log tests are `tests/unit/test_care_log*.py`, `tests/unit/test_care_logs.py`, the statistics import's in `tests/unit/recorder/` and the calendar tests in `packages/aionanit/tests/test_rest.py`.

---

## Part 2 — Start the dev HA instance and add Nanit

```bash
just dev
```

Open http://localhost:8123, then:

1. Go to **Settings → Devices & Services → Add Integration** and search for **Nanit**
2. Tick **Read-only mode**: up to Part 7, this guide only watches
3. Enter your Nanit **email** and **password**, then the code Nanit sends you

**Verify:**
- [ ] **Settings → Devices & Services → Nanit → Configure → Care logs** shows **Save diaper, feeding and pumping totals for long-term charts**, **Show notes and who logged each entry** and **Say in the note when an entry was added from Home Assistant**, all unticked

Then tick **Save diaper, feeding and pumping totals for long-term charts** and submit. The integration reloads.

---

## Part 3 — Sensors

Open the baby's camera device. A baby without a camera has no device: find its sensors under **Settings → Devices & Services → Entities** by the baby's name.

- [ ] Eight care log sensors: Last diaper change, Last feeding, Last pumping, Diaper changes today, Feedings today, Bottle volume today, Nursing time today, Pumped volume today
- [ ] Each "last" sensor shows the newest entry of its kind in the Nanit app, with its type, amount or minutes as attributes
- [ ] The "today" sensors match today's entries in the app, counted from local midnight

The app's own list rounds some amounts and drops seconds from nursing times, so a difference of a few mL or a minute is expected. If the account has no Care Logs from the last 7 days, the sensors are added disabled: enable them under **Entities**.

Then the sleep sensors, against the app's sleep list:

- [ ] Five sleep sensors: Last sleep start, Last sleep end, Last sleep length, Sleep today, Sleep sessions today
- [ ] Last sleep start, Last sleep end and Last sleep length match the start, end and length of the newest finished sleep: a camera sleep that Nanit marks eligible (camera sleep needs an Insights plan, see the README) or a nap logged by hand (sleeps that overlap or touch count as one). If it is a camera sleep no poll saw whole, Last sleep start and Last sleep length show unknown (see the README)
- [ ] Sleep today and Sleep sessions today match today's sleep, counted from local midnight: a night that began before midnight adds only its part after midnight to the total, and counts as a session of the day it began

The app groups a night its own way, so work today's total and count out from its list. If the account had no usable sleep from the last 7 days, the sleep sensors are added disabled: enable them under **Entities**.

---

## Part 4 — Calendar

Open **Calendar** and tick the baby's **Care log** calendar.

- [ ] Today's entries match the app by kind, time and amount, such as "Bottle, 90 mL" or "Nursing, 15 min"
- [ ] Opening a bottle shows when it was logged, but no note and no "Logged by"
- [ ] With **Show notes and who logged each entry** ticked in the options, the bottle also shows its note and "Logged by" the person's name and relation
- [ ] Last night's sleep, if Nanit marks it eligible, shows as "Sleep" with its length, such as "Sleep, 10 h 45 min", from when the camera saw the baby fall asleep to when it woke, described as "Detected by the camera" (or "Started by the camera, ended by hand" if someone ended it in the app)
- [ ] For an eligible night the camera ended that crosses midnight: yesterday's day view, today's day view and the week view each show it once, with the same start and end

---

## Part 5 — Long-term statistics

The first import reads the whole history in the background, a few seconds for a young baby.

- [ ] **Developer tools → Statistics** (**Settings → Tools → Statistics** on newer versions) lists the baby's statistics, such as "<baby name> Bottle volume" and "<baby name> Wet diapers"
- [ ] A **Statistics graph** card with "<baby name> Diaper changes", chart type **Bar**, period **Day** and stat type **Change** shows one bar per day; a few past days match the app's count of entries that started that day

---

## Part 6 — A new entry and a deleted one

1. In the Nanit app, log a diaper change dated earlier today, in an hour that has already ended, such as two hours ago

- [ ] Within about 5 minutes: **Diaper changes today** goes up by one and the calendar shows the entry (reopen the calendar or reload the page: an open view can keep its answer for up to 5 minutes)
- [ ] By about 10 minutes past the next full hour: today's bar for "<baby name> Diaper changes" goes up by one

2. Delete that entry in the app

- [ ] Within about 5 minutes: the sensor and the calendar drop it
- [ ] By about 15 minutes past the next full hour: the bar drops it too (a lowered number waits for a second read, 5 minutes after the first, that agrees)

3. In the app, log a finished nap dated earlier today, with a gap before and after it to any other sleep (a nap that starts as another sleep ends counts as part of it)

- [ ] Within about 5 minutes, at the next poll: **Sleep today** and **Sleep sessions today** go up by the nap, and if it is the newest sleep, **Last sleep start**, **Last sleep end** and **Last sleep length** show its start, end and length
- [ ] Once 5 minutes have passed since the calendar last fetched today, reopen it: it shows "Nap" with its length and when it was logged

4. Delete that nap in the app

- [ ] Within about 5 minutes, at the next poll: the sleep sensors drop it
- [ ] Once 5 minutes have passed since the calendar last fetched today, reopen it: the nap is gone

---

## Part 7 — Add entries from Home Assistant

Everyone on the Nanit account sees these entries, and may get a notification for each. To keep them out of the charts, untick **Save diaper, feeding and pumping totals for long-term charts** in **Configure → Care logs** first, and tick it again after this part.

1. In **Developer tools → Actions** (**Settings → Tools → Actions** on newer versions), choose **Nanit: Add diaper change**, pick the baby's **Care log** calendar and a kind, and perform it

- [ ] It is refused: the account is in read-only mode. Nothing new is in the Nanit app

2. Untick read-only mode in **Configure → Read-only mode**, then perform the action again with the note "HA test"

- [ ] It ends without an error, and **Last diaper change** and **Diaper changes today** change at once
- [ ] The Nanit app shows the diaper change with its time, kind and note

3. Do the same with **Nanit: Add bottle feed** (4 fl oz), **Nanit: Add nursing** (8 and 6 minutes, started 30 minutes ago) and **Nanit: Add pumping** (2 and 1.5 fl oz, 15 minutes, started 40 minutes ago)

- [ ] The app shows each with the start, amounts and minutes given
- [ ] The calendar shows all four (reopen it), the nursing session 14 minutes long and the pumping session 15

4. Delete the four entries in the app

- [ ] Within about 5 minutes the sensors drop them, and so does the calendar once you reopen it

---

## Part 8 — Restart

```bash
just dev restart
```

- [ ] On the same day, the sensors come back with the same values, unless the 7 days read after the restart no longer returns a sleep the integration remembered, whole and eligible (see the README)
- [ ] The charts are unchanged

---

## Part 9 — Import off

1. In **Configure → Care logs**, untick **Save diaper, feeding and pumping totals for long-term charts** and submit

- [ ] The statistics are still listed and charted, and stop updating

---

## Part 10 — Stop the dev instance

```bash
just dev stop
```

To wipe all state, including the imported statistics, for a fresh test next time:

```bash
just dev reset
```

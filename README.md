# Nanit — Home Assistant Integration

<p align="center">
  <img src="custom_components/nanit/brand/icon@2x.png" alt="Nanit" width="128" />
</p>

<a href="https://github.com/wealthystudent/ha-nanit">
  <img src="docs/star-banner.svg" alt="Star this repo to help us get an official Nanit API" width="100%" />
</a>

---

> **Monitor your baby — right from Home Assistant.**
>
> Live streams, nursery sensors, night light control, and automations — all from your HA dashboard. Works with all Nanit cameras and the Sound & Light Machine.

<p align="center">
  <img src="docs/images/nanit-card.png" alt="Nanit dashboard card" width="420" />
</p>

## Requirements

- Home Assistant **2025.12** or newer
- A Nanit account with email/password
- [HACS](https://hacs.xyz/) (recommended)

## Installation

### HACS (recommended)

1. Open **HACS → Integrations → ⋮ → Custom repositories**.
2. Add `https://github.com/wealthystudent/ha-nanit` as **Integration**.
3. Install **Nanit**, then restart Home Assistant.

### Manual

1. Download `nanit.zip` from the [latest release](https://github.com/wealthystudent/ha-nanit/releases/latest).
2. Extract it into `config/custom_components/nanit/` in your Home Assistant configuration directory.
3. Restart Home Assistant.

Use the release zip, not a copy of the repository: the source on `main` carries a placeholder version that release builds replace.

### Try a change before it's released

**Betas** come out about once a week. In HACS, open **Nanit → ⋮ → Redownload** and pick the newest beta under **Need a different version?**.

**Test builds** exist for every merged change and every pull request, minutes after they're pushed. They're for trying a fix right away:

1. Sign in to GitHub and open the [test builds](https://github.com/wealthystudent/ha-nanit/actions/workflows/test-build.yaml). Runs on `main` have what is merged. For a pull request, open its **Checks** tab → **Test Build**.
2. Open the newest green run and download the file under **Artifacts**. They're kept for 30 days.
3. [Back up Home Assistant](https://www.home-assistant.io/common-tasks/general/#backups).
4. Delete `config/custom_components/nanit/` and put the `nanit` folder from the zip in its place. Use the File editor, Samba or SSH app, or your own access to the config folder.
5. Restart Home Assistant. The version shown for Nanit ends in the commit you installed, such as `0.0.0-main.g1a2b3c4`.

To go back, use **Redownload** in HACS (or the release zip) and restart. If something still looks wrong, restore the backup.

A pull request's build runs code nobody may have reviewed yet, with access to your Home Assistant. Install one only if you trust who wrote it, or once a maintainer has approved it. Tell us how it went in the pull request or [issue](https://github.com/wealthystudent/ha-nanit/issues).

## Setup

1. Go to **Settings → Devices & Services → Add Integration → Nanit**.
2. Enter your Nanit email and password.
3. Enter the MFA code sent to your device (use the latest code — they expire quickly).
4. Done — all devices on your account (cameras and Sound & Light Machines) are discovered automatically.

A Sound & Light Machine that isn't paired to any baby in the Nanit app is picked up too, as its own device named after the machine. That includes one set up only in the **Nanit Sound + Light** app (the standard Nanit app no longer lets you pair a Sound & Light Machine), even on an account with no baby or camera. This is new, so please open an issue if one shows up but doesn't respond.

If a machine still isn't found, add it by hand under **Settings → Devices & Services → Nanit → Configure → Add Sound & Light Machine by ID**. The ID is the part after `Nanit-` in the machine's network name (for example `L151ABC1234567`, shown in your router's client list), and the IP address is optional. To remove it again, delete its device on the device page. A machine you added by hand that is later found automatically stays one device.

## What you get

**Per camera:**
- 📷 Live camera stream (RTMPS)
- 🌡️ Temperature & humidity sensors
- 👁️ Motion & sound detection
- 😴 Sleep state: asleep, awake or out of bed, as the Nanit app's activity timeline shows it (see [Sleep state](#sleep-state))
- 💡 Night light switch
- 🔊 **Sound machine** — Play resumes the camera’s last sound, even after a Home Assistant restart. Under Configuration, set **Sound Machine Duration** for each camera to 30 minutes, 1, 2, 4, 8, 12 or 24 hours (default), or Continuous (the Nanit app’s **None** timer). Changing the duration leaves current playback alone. Pressing Play or choosing a track starts the full duration again.
- 🔌 Camera power switch
- 🔄 Restart button (see [Restarting the camera](#restarting-the-camera))
- 🍼 Care Logs: last diaper change, feeding and pumping, plus today's diaper and feeding counts, bottle and pumped volume, and nursing time, a calendar of the logged entries, actions that [log a diaper, bottle, nursing or pumping session](#add-to-care-logs-from-home-assistant) from a button or an automation, and, when switched on, hourly long-term statistics for charts (see [Care Logs](#care-logs))
- 🛌 Sleep: when the baby's last sleep started and ended, how long it lasted, and today's sleep and sleep count, from the camera's sleep sessions and the naps logged in the app, which the care log calendar shows too (see [Sleep](#sleep))

**Sound & Light Machine** (works standalone or paired with a camera):
- Power, sound, and light switches
- Sound track selector, volume & brightness controls
- Favorite selector for the light and sound combinations saved in the Nanit Sound + Light app
- Temperature & humidity sensors
- Battery level & charging status
- Firmware version (diagnostic)
- WiFi signal strength (diagnostic, disabled by default)
- Clock display switch & clock brightness

Some entities are disabled by default. Enable them in **Settings → Devices & Services → Nanit → Entities**.

> Coming from [nanit-sound-light](https://github.com/com6056/nanit-sound-light)? That integration has merged into this one. Its [migration guide](https://github.com/com6056/nanit-sound-light/blob/main/MIGRATION.md) maps every entity id.

## Sleep state

Each camera gets two sensors from the activity timeline in the Nanit app, where the camera's sleep detection records the baby falling asleep, waking up, and being put in or taken out of bed:

| Sensor | Shows |
| --- | --- |
| Sleep state | **Asleep**, **Awake** (in bed) or **Out of bed** |
| Sleep state since | When the current state started, by the time the app shows for the event |

- The state follows the timeline, not the live video. Nanit adds each event to the timeline some minutes after it happens (about 5 to 20 minutes in testing), so the sensor changes that much later too, while **Sleep state since** carries the time the event actually happened.
- *Asleep* starts when the baby falls asleep, is put down already asleep, or falls asleep while a parent is there. *Awake* starts when the baby wakes up (with or without a parent there) or is put in bed awake. *Out of bed* starts when the baby is taken out, awake or asleep. A parent's visit that changes neither leaves the state as it was. "Woke for the day" is something the app works out, not a timeline event, and has no sensor.
- The first poll after a start reads the newest 100 timeline entries, which reach back a day or two, so the state is known again straight after a restart. Each poll after that reads the entries of the last hour by when they happened, so an event Nanit adds late is still picked up however much motion and sound come with it, and a quiet hour downloads nothing. The sleep events go into a log of the last 48 hours, so the state holds through long stretches without one. It also reads the newest 100 entries again every 3 hours, after more than 30 minutes without a successful poll, and after an hour so busy that Nanit's 50-row limit cuts it short. An event Nanit later removes from the timeline stops counting once a poll sees it gone: within the hour for a recent event, or at the next 3-hourly read for an older one. The state then goes back to the one before it.
- The state is unknown until the timeline holds one of those events. If the first poll finds none (sleep tracking turned off, say), the sensors are added disabled; enable them under **Settings → Devices & Services → Nanit → Entities**.
- Sleep events come with a Nanit Insights plan. When a plan ends, Nanit doesn't refuse the timeline. It goes on answering but records no new sleep events, so the last state would stay forever. The integration reads each baby's plan from the device list that the camera's WiFi sensors already fetch every 5 minutes, so while those sensors are enabled this costs no extra requests and a plan that ends is noticed within about 10 minutes (the WiFi sensors' poll, then the sleep reader's). With them disabled, the integration reads the device list itself, at most once an hour (every 10 minutes while the plan has no sleep tracking), and a plan that ends may take up to an hour to notice. While the plan has no sleep tracking, the integration doesn't ask for the timeline, both sensors show unknown, and Home Assistant's log shows a warning once. If the plan has none when the sensors are first added, they are added disabled, as above. Once a plan includes sleep tracking again (within about 10 minutes), the next poll reads the newest 100 entries afresh. Events from before the plan ended don't count, so the sensors stay unknown until Nanit records a new one. A plan that shows sleep tracking again less than about 30 minutes after the last device list that showed it (a billing hiccup, say) is not taken as having ended, and earlier events still count. With the WiFi sensors disabled the device list is read less often, so a short lapse usually counts as a real one. So does any lapse, even a brief one, that a reload or restart happens during: the sensors then stay unknown until Nanit records a new event. A restart after the renewal doesn't know when the plan ended, so until that new event it can show the state from before the plan ended again.
- If Nanit can't be reached when the integration starts, the sensors are added, show unavailable, and fill in at the first poll that succeeds. If Nanit refuses the timeline at startup (HTTP 403), the camera gets no sleep sensors until the integration reloads. If Nanit refuses or throttles it later, the sensors show unavailable and the integration waits as it does for [Care Logs](#care-logs): an hour after a refusal, or as long as Nanit asks after a slow-down. A manual refresh during that wait doesn't ask Nanit for the timeline either.

## Care Logs

The diaper changes, bottles, nursing and pumping sessions you log in the Nanit app's Care Logs show up as sensors for each baby: on the baby's camera device when that camera is set up, and otherwise on their own, named after the baby (such as "Spare room last diaper change"). A baby without a camera gets them too, once at least one camera or Sound & Light Machine on the account has set up. The sensors belong to the baby and to the sign-in: two sign-ins that see the same baby each get their own set, and a camera moved to another baby doesn't carry the first baby's sensors over. On startup or reload, if Nanit returns a complete, non-empty list of babies, the integration removes the care log sensors of babies no longer on that list, once every listed baby's own sensors are registered. Calendars follow the same rule separately. Care Logs don't need an Insights plan; Nanit offers them to Owner and Admin accounts. Sleep has five sensors of its own (see [Sleep](#sleep)). Solids and medications aren't exposed yet.

| Sensor | Shows |
|---|---|
| Last diaper change | When, with the type (pee, poo, mixed or dry) as an attribute |
| Last feeding | The newer of the last bottle and the last nursing session, with the bottle's amount in mL or each side's minutes as attributes |
| Last pumping | When, with the amount in mL and the minutes as attributes |
| Diaper changes today | How many since midnight, with a count for each type as attributes |
| Feedings today | Bottles and nursing sessions since midnight, with a count of each as attributes |
| Bottle volume today | Total logged in bottles since midnight |
| Nursing time today | Minutes of nursing since midnight, both sides together |
| Pumped volume today | Total pumped since midnight |

The volume sensors report millilitres, which Home Assistant shows in fluid ounces when your unit system is US customary. The "today" sensors start again from zero at midnight in Home Assistant's time zone.

The sensors only show entries. You can [add one from Home Assistant](#add-to-care-logs-from-home-assistant); changing and deleting entries is done in the Nanit app. A change to an entry from the last 24 hours, including one logged after the fact, shows up within 5 minutes. A change to an entry from the last 7 days shows up after the integration next reloads. If the account has no Care Logs from the last 7 days when the sensors are first added, they are added disabled. Enable them under **Settings → Devices & Services → Nanit → Entities** once you start logging. If Nanit can't be reached for them when the integration starts, the sensors are added enabled, show unavailable, and fill in at the first poll that succeeds. If Nanit refuses a request for a baby's Care Logs (HTTP 403, for example for an account whose role can't read them), the sensors show unavailable and the integration asks again once an hour instead of every 5 minutes, or at once when it reloads. If Nanit asks it to slow down (HTTP 429), it asks nothing for as long as Nanit asks, at least 5 minutes and at most 24 hours (15 minutes when Nanit gives no wait it can read); during a wait of more than an hour the sensors check once an hour whether it is over. Either answer holds back every read of that baby's Care Logs on that sign-in, the sensors', the calendar's and the statistics import's alike, whichever of them got it. The [actions](#add-to-care-logs-from-home-assistant) wait only when Nanit asks to slow down: while it refuses reads, an entry is still sent. When Nanit refuses an entry, reading goes on as before.

A few limits to know about:

- After a restart or reload, the sensors look back only 7 days. A "last" sensor whose entry is older than that shows unknown until you log a newer one.
- A nursing session counts toward the day it started, even when it runs past midnight.
- The "today" sensors start again at the first poll after midnight, so up to 5 minutes late.
- An entry dated up to an hour in the future already counts.
- The "today" sensors don't record long-term statistics: theirs would run low whenever an entry is logged after midnight for the day before. For charts over time, use the [care log statistics](#care-log-statistics).

Like any sensor, these are kept in Home Assistant's history, visible to everyone who can use your Home Assistant, and available to voice assistants you expose them to.

**Settings → Devices & Services → Nanit → Configure → Care logs** has three choices: **Save diaper, feeding and pumping totals for long-term charts**, for the [care log statistics](#care-log-statistics), **Show notes and who logged each entry**, for the [care log calendar](#care-log-calendar), and **Say in the note when an entry was added from Home Assistant**, for the [actions](#add-to-care-logs-from-home-assistant). All are off until you turn them on, and setup doesn't ask about them. Changing any of them reloads the integration.

### Add to Care Logs from Home Assistant

Four actions add an entry to a baby's Care Logs in Nanit, so that a button on a dashboard, a switch by the changing table or an automation can log it. Everyone on the Nanit account sees the entry in the app, like one logged there.

| Action | What you give |
|---|---|
| `nanit.add_diaper_change` | `kind`: `pee`, `poo`, `mixed` or `dry` |
| `nanit.add_bottle_feed` | `amount` and `unit` (`ml` or `fl_oz`) |
| `nanit.add_nursing` | `left_minutes` and `right_minutes`, or just one of them |
| `nanit.add_pumping` | `left_amount` and `right_amount` (or just one), `unit`, and `minutes`, how long it took |

Each one also takes:

- `calendar` (always needed): the baby's **Care log** calendar. It says which baby the entry is for, and which sign-in sends it. It has to stay enabled for the actions to work.
- `time`, for a diaper or a bottle: when it happened. Left out, that is now.
- `start`, for nursing or pumping: when it began. Left out, the session is taken to have just ended. A session has to be over: with a start given, its length must fit before now.
- `note`: up to 500 characters.

This logs a wet diaper with a tap on a dashboard button:

```yaml
type: button
name: Wet diaper
icon: mdi:water
tap_action:
  action: perform-action
  perform_action: nanit.add_diaper_change
  data:
    calendar: calendar.nursery_care_log
    kind: pee
```

Put it next to the baby's **Last diaper change** tile: the tile changes to show that the entry is in. The tile can also be the button itself, with the same `tap_action`; add `hold_action` with `action: more-info` to keep its details a long press away. With two babies, make one button for each.

And this logs a bottle in a script or an automation:

```yaml
action: nanit.add_bottle_feed
data:
  calendar: calendar.nursery_care_log
  amount: 4
  unit: fl_oz
  note: Took it slowly
```

What to know:

- **When the action ends without an error, Nanit accepted the entry.** If the care log sensors are available, an entry from today or the last 24 hours changes them at once: today's totals if it is from today, and a "last" sensor if it is the newest of its kind. If a sensor that should change doesn't, Nanit's answer may have been one the integration couldn't read: look in the Nanit app before you add the entry again. An older entry can change a "last" sensor if it is the newest of its kind and within the next read of the last 7 days, for example after a reload. The calendar shows the entry the next time it asks for its events, and the long-term statistics after their next read of that hour.
- **An error says what happened.** Most say that nothing was sent, or that the entry wasn't saved. If the connection breaks before Nanit's answer arrives, nobody can tell, and the error says "Nanit may have saved this entry. Check the Nanit app before trying again." The integration never sends an entry a second time by itself, so that a slow connection doesn't log a bottle twice.
- Pressing a button twice logs two entries, as in the app. To correct or delete an entry, use the Nanit app.
- Entries go to Nanit's cloud, so adding one needs an internet connection. Nothing is queued to be sent later.
- Amounts are sent in mL, to a hundredth: 4 fl oz is 118.29 mL, which the Nanit app may show rounded, as 120 mL. The most is 1,000 mL (about 33 fl oz) and 180 minutes for each number.
- Nanit doesn't accept with a new nursing entry which side came last, so the **Last side** its app shows may be wrong. You can change it in the app.
- Times are in Home Assistant's time zone unless you give an offset. They can't be in the future or before 2014. In the hour that comes twice when the clocks go back, a time means the first one; a time the clocks skipped when they went forward is refused.
- With **Say in the note when an entry was added from Home Assistant** on, "Added from Home Assistant" is added to the note, which leaves 472 of its 500 characters for yours. Nanit shows the entry as logged by the person whose sign-in the integration uses, whoever pressed the button.
- Whoever runs the action needs permission to control the calendar. In [read-only mode](#read-only-mode-optional) the actions are refused.
- Home Assistant itself keeps what an action was called with, the note included: in its database, in the traces of the automation or script that called it, and in its log when debug logging is on, or when an action fails that was started without waiting for its result. The integration itself writes none of it to the log.


### Sleep

Five more sensors for each baby, next to the care log sensors, show sleep: the sessions the camera detects, and the naps logged by hand in the app.

| Sensor | Shows |
|---|---|
| Last sleep start | When the most recent finished sleep began |
| Last sleep end | When it ended |
| Last sleep length | How long it lasted, in minutes |
| Sleep today | Hours asleep since midnight |
| Sleep sessions today | How many sleeps began since midnight |

Sleeps that overlap or touch, such as a camera session inside a nap you logged, count as one sleep for the start, the end, the length, the day's total and the count. Two camera sessions with a gap between them stay two sleeps, the way Nanit lists them, and the gap doesn't count toward the total, unless a nap you logged covers it. A night that began before midnight adds only its part after midnight to today's total, and counts as a session of the day it began. The two length sensors are durations, so you can show them in another unit in the entity's settings.

What to know:

- Camera sleep needs a Nanit Insights plan. Naps logged by hand don't. The integration uses a camera session only if Nanit marks it "eligible", in the sensors and the calendar alike. On the accounts checked so far:
  - With a plan, recent camera sessions had that mark and nearly all older ones didn't. How many days back seems to depend on the plan.
  - After a plan ended, no camera session had it, so camera sleep left the calendar, past nights included.
- A sleep counts once it has ended: a camera session shows up a few minutes after it ends, once Nanit has finished it and the next 5-minute poll reads it. For whether the baby is asleep right now, see [Sleep state](#sleep-state): these can't stand in for it.
- The three "last" sensors describe the same sleep: the most recent one that has finished, whether the camera saw it, you logged it as a nap, or both. While the baby is asleep, they show the sleep before.
- After a restart or reload the sensors look back 7 days, and they remember a sleep for at most 7 days after it ended. A "last" sensor with no sleep in that time shows unknown.
- When a plan ends, naps logged by hand still count, and camera sleep leaves the sensors. The three "last" sensors then show your most recent logged nap, or unknown, and the two "today" sensors count naps only.
  - Camera sleep the polls still see (they look back 24 hours, or to midnight if that is further back) goes at the first poll after Nanit stops marking it eligible.
  - Camera sleep that ended before that, which the sensors only remember, goes once the integration has seen in Nanit's device list that the plan has no sleep tracking: usually within about 10 minutes. Until then the "last" sensors can show it. The [Sleep state](#sleep-state) section says when that list is read. While the list last showed sleep tracking, the sleep sensors' own poll doesn't ask for it again. So with the WiFi sensors and the Sleep state sensors all disabled, that sleep can stay until a reload or restart, or until 7 days after it ended.
  - After a poll that succeeded without sleep tracking, the poll that notices tracking is back looks back 7 days, as after a restart. Camera sleep that Nanit returns as eligible then counts again. While the device list last showed no sleep tracking for this baby, the sleep sensors' poll reads the list again if its last read was over an hour ago. So with the WiFi sensors and the Sleep state sensors all disabled, a renewed plan is usually noticed within about an hour and 5 minutes. A poll that waits out a refusal or slow-down from Nanit, a read that fails, or an answer without the plan's details can delay it.
- While a plan is active, the "last" sensors can keep showing a camera sleep from further back than the plan reaches, if there has been no sleep since. A reload or restart clears it if Nanit no longer marks it eligible.
- Nanit can cut short a camera session that began before what the integration asked it for. Polls after the first look back 24 hours, so from 23½ hours after a session began a poll can't tell its start from a cut one, and the session keeps the start an earlier poll saw. A camera session no poll saw whole gives no start: one that lasted more than 23½ hours, or, after a restart, one from the first half hour of the 7 days read. If it begins the most recent sleep, Last sleep start and Last sleep length show unknown, and an older sleep doesn't stand in.
- Polls after the first look back 24 hours, or to midnight if that is further back. A nap logged, or moved to a time, further back than that shows up the next time a poll looks back 7 days, if it falls within them, as after a reload or after more than 24 hours without a successful poll. A sleep deleted in the app once the polls no longer see it (a nap that began before what they look back to, or a camera session that ended before it) stays in the sensors until a poll that can see it again (one that looks back 7 days), or until 7 days after it ended. A camera session can go sooner, when a plan ends (above).
- If the account had no usable sleep from the last 7 days when the sensors are first added, they are added disabled, like the other care log sensors. If Nanit can't be reached then, they are added enabled and show unavailable until a poll succeeds.
- Sleep isn't in the long-term statistics. Home Assistant's history keeps the sensors' states like any sensor's.

### Care log calendar

Each baby gets a **Care log** calendar, on the camera's device (a baby without a camera gets one of its own, named after the baby). It shows the diaper changes, bottles, nursing and pumping sessions logged in the app, sleep, and any other kind of entry by its name. You can't add or edit events in the calendar itself; to add an entry, use the [actions](#add-to-care-logs-from-home-assistant).

- Each event's title is the kind and its main number, such as "Bottle, 30 mL" or "Nursing, 15 min". Volumes follow your unit system. The description has the rest: each side's minutes or amounts, and when the entry was logged.
- Nursing runs for both sides' minutes together and pumping for its duration. A diaper change, a bottle, or an entry without a length is shown as a one-minute event from the moment it happened, cut short at midnight so it stays on its day, and just before the clocks go back. A range includes it when it happened inside the range. A session that crosses a backward clock change and is shorter than the amount the clocks go back would end before it started on the clock, which Home Assistant rejects, so it is shown the same way, with its real length still in its title (for pumping and other kinds, in its description).
- Entries are fetched from Nanit when the calendar is opened or asked for a range, and kept in memory for up to 5 minutes, then dropped. Nothing is stored. A range of more than 25,000 entries is shown but not kept. Depending on the Home Assistant version, an open calendar view refreshes at each Care Logs poll, or only when you change the view or reload the page; an answer fetched less than 5 minutes earlier can be reused for it. If Nanit can't be reached, the calendar shows an error for that range. After Nanit refuses or throttles a request for the baby's Care Logs, the calendar shows that error without asking Nanit until the wait described above for the sensors is over. After a refusal it also stops showing what it kept or was still fetching. While Nanit throttles, an answer fetched less than 5 minutes earlier is still shown.
- Nanit finds entries by when they started, so the calendar also asks for the 24 hours before the range, to catch a session that began earlier. A session that began more than 24 hours earlier can be missed. Nothing before 2014 or more than a year ahead is asked for, so a range outside those dates is empty.
- Sleep runs from when it began to when it ended, except across the clocks going back, as above. A camera session is titled with its length, such as "Sleep, 7 h 30 min", and its description says "Detected by the camera", or "Started by the camera, ended by hand" when someone ended it in the app. A nap logged by hand is titled like "Nap, 45 min", and its description says when it was logged, when Nanit gives that time. A sleep still going on isn't shown, and neither is one longer than 24 hours. Camera sleep is shown only while Nanit marks it eligible, which needs an Insights plan (see [Sleep](#sleep)).
- Nanit cuts a camera session short near the edges of the time it is asked for, so each request the calendar sends (a long range is asked for in parts) also asks for up to 25 hours past its part of the range, but no further than an hour from now unless its part itself reaches further. The calendar shows a camera session only when Nanit returned it whole. A camera session that began more than 23 and a half hours before the range starts isn't shown.
- The calendar never has a current event: its state is always off, so nothing from an entry reaches Home Assistant's history that way.

With **Show notes and who logged each entry** on (it is off by default), each event's description also shows its note and "Logged by" the person's name and relation to the baby (a camera session shows only its note: nobody logged it). Anyone who can read the calendar can see them, automations that use the calendar can copy them, and a voice assistant you expose the calendar to can receive them. On current Home Assistant versions a user needs read permission for the calendar; on 2025.12 any signed-in user can read calendar events. Home Assistant's debug logs and backups can hold copies of what an automation did with them. Home Assistant can also write a calendar answer, notes and names included, to its own log without any automation: with debug logging on for `homeassistant.components.websocket_api`, it logs every message it sends to an open calendar view, and when a browser can't keep up it logs an error that includes the last message waiting to be sent. Check the log before you share it. Even when this is off, the calendar shows care routines, times and amounts. Changing the choice reloads the integration and drops everything the calendar kept in memory.

### Care log statistics

With **Save diaper, feeding and pumping totals for long-term charts** on, each baby's care logs are kept as hourly long-term statistics in Home Assistant's recorder, for charts over weeks and months. Each baby gets up to 18:

- Diaper changes, one for each type (pee, poo, mixed and dry), and wet diapers (pee and mixed) and dirty diapers (poo and mixed), as doctors count them: a mixed diaper counts in four
- Bottle feeds and bottle volume
- Nursing sessions and nursing time, together and for each side
- Pumping sessions, pumped volume (together and for each side) and pumping time

Counts are numbers of entries, volumes are in mL and times in minutes. The names begin with the baby's name, such as "Nursery Bottle volume", and the ids look like `nanit:<code>_bottle_volume`, where the code is a one-way code made from the baby's Nanit id, not the id itself. A statistic starts at the hour of its first entry, and a kind never logged gets none. Pick them in a **Statistics graph** card, or find them in **Developer tools → Statistics** (**Settings → Tools → Statistics** on newer Home Assistant versions).

To chart a daily total, add a **Statistics graph** card with the statistic, set the period to **Day**, the chart type to **Bar** and the stat type to **Change**: each bar is that day's total. Week and month work the same way. These statistics are running totals, so **Sum** draws the total since the statistic began instead, which only goes up.

How it reads and writes:

- An entry counts in the hour it is dated. A nursing or pumping session's whole time counts in the hour it started. The rows are on UTC hours, so in a time zone offset from UTC by 30 or 45 minutes a daily bar can include a slice of the neighbouring day.
- About 5 minutes after each hour, the import reads the last 25 hours from Nanit, so a new entry is on the chart soon after its hour ends. Once a day, after every restart or reload, and after Home Assistant was off for more than a day, it reads the whole history instead, one request per 90 days: from 30 days before the earlier of the baby's birth date and the date the baby was added to Nanit, or three years back when Nanit gives neither. An edit to an older entry shows after that read. If that read fails, its two reads disagree, or it has to leave a kind of entry as stored (see the next point), the next one waits about 3 hours, and the hourly reads go on meanwhile. After Home Assistant was off for more than a day, entries from before the last 25 hours then show once that read succeeds. That read also reaches back to the first hour already stored, if that is earlier, so every stored hour is checked. If Home Assistant's clock goes back, the import waits until it has caught up with the hours already stored.
- Anything that would lower a number (a deleted entry, a smaller amount, an entry moved to another hour) is written only after a second read (with one exception after a reload, below), at least 5 minutes later, agrees with the first on every entry. When the two don't agree, nothing is written for that baby until a later read. A read that holds a row Nanit sent in a form the integration can't use, or a diaper, feeding or pumping entry dated outside the range asked for, can't confirm such a change. The kinds of entry it would lower (diapers, bottle feeds, nursing or pumping) are then left as stored, each with all of its statistics, and the other kinds are written. So a diaper logged late for an older day still arrives while a deleted bottle waits. Other entries of that kind from before the last 25 hours wait with it. Those of the last 25 hours wait too when the hourly read would also lower one of them and can't confirm it. The Nanit app doesn't let an edit change an entry's kind, so an edited or moved entry waits or is written as a whole. Bottle feeds, nursing sessions and pumping sessions still count when a volume or duration can't be used. Only that measurement is left out of the totals, as on the care log sensors, and it counts again once Nanit sends a usable one. If leaving it out lowers a stored hour, the second-read rule above applies.
- An entry moved from before the last 25 hours into them counts twice until the next read of the whole history that succeeds.
- Writes aren't read back from the recorder. A write that is lost, or that the recorder applies late, is put right by the next read of the whole history. When the integration reloads while a database backup still holds back the import's last write, a number can also go down after one read instead of two until the next read of the whole history.
- Requests wait out Nanit's refusals and slow-downs as the sensors' do (see above). Nothing is read or written while the recorder isn't recording, for example after the `recorder.disable` action, or while polling is turned off in the entry's system options.

Two Nanit sign-ins in this Home Assistant that see the same baby share one set of statistics, written by one of them: of the sign-ins with the import on that have read the baby's care logs, the one added to Home Assistant first. If that one is removed, turned off or fails to start, or Nanit keeps refusing it (it is still refused when it asks again 3 hours or more after the first refusal), the other carries on the same statistics, and from its next read of the whole history they follow what that account reads from Nanit. If Nanit keeps refusing both, or keeps refusing one and the other hasn't read the care logs since it was last loaded, they take turns, the one whose last read failed longest ago first. Each asks again once its own hour's wait after a refusal is over, and whichever Nanit lets in writes. Once Nanit lets the first one in again while the other is writing, it takes its turn back the next time its own care log sensors or calendar read from Nanit. Outside those turns, a shorter refusal or a slow-down doesn't hand over.

Privacy and control:

- The statistics show care routines, times and amounts to anyone who can read statistics in this Home Assistant. The recorder's include and exclude settings don't apply to them, and they stay until you delete them.
- Each baby adds up to 18 rows per hour from its first entry on: roughly 160,000 rows and 11 MB of database for a year.
- Turning **Save diaper, feeding and pumping totals for long-term charts** off stops the import and keeps what was already imported. With another Nanit sign-in that sees the baby and has the import on, that one carries on.
- To delete them for good, in this order: turn the import off on every Nanit sign-in that sees the baby, restart Home Assistant, then in **Developer tools → Statistics** search for the baby's name, select the statistics and choose **Delete selected statistics**. The restart makes sure no write of the import is still on its way to the recorder.
- With debug logging turned on for Home Assistant's recorder, the log shows each write in full: the statistic names with the baby's name, the ids, and every hour's numbers (never notes or caregiver names). Check such a log before you share it.

## Restarting the camera

Each camera has a **Restart camera** button in its device's Configuration section. It sends the same restart as **Settings → camera → Advanced → Reboot camera** in the Nanit app. The camera goes offline while it restarts, and the app allows it about two minutes to come back.

- A second press within two minutes is refused, so the camera isn't restarted again while it's coming back.
- The press waits up to 10 seconds for an answer and shows an error if the camera refuses. A camera can restart without answering. In one test no answer came back from a Pro, which stopped streaming about 20 seconds after the press and was back about 90 seconds after it. Home Assistant doesn't wait to see the camera come back.
- It goes through Nanit's cloud connection, which Home Assistant always uses for the camera. The Nanit app only offers it while it's connected to the camera on your network.
- The Nanit app only shows this option on second-generation cameras and later, so a first-generation camera may ignore or refuse it.
- Don't put it on a schedule. The app sends it with its "force" flag set, which may also restart a camera in the middle of a firmware update.

## Read-only mode (optional)

Turn on **Read-only mode** during setup, or later under **Settings → Devices & Services → Nanit → Configure → Read-only mode**, if Home Assistant should only *watch*. It gives Home Assistant no control over device settings, and adds nothing to Care Logs:

- You get the camera stream, temperature and humidity, motion and sound detection, the sleep state sensors, the Care Logs sensors, the sleep sensors and the care log calendar. (Viewing the stream still asks the camera to stream, as it always does.)
- There are no switches, buttons, lights, numbers, selects or media players. Nothing in Home Assistant (dashboards, automations, scripts or a voice assistant) can put the camera to sleep, restart it, change the night light or volume, or control a Sound & Light Machine.
- The camera has no on/off. A direct `camera.turn_off` or `camera.turn_on` call is refused.
- The [actions that add to Care Logs](#add-to-care-logs-from-home-assistant) are refused.
- A read-only **Camera Power** binary sensor (on = awake, off = asleep) takes the place of the power switch, so you can still see, and automate on, whether the camera is asleep. It exists only in this mode.

Turning it on removes the control entities, so **automations and scripts that use them stop working** while it's on. Turning it off brings them back with the same names and entity IDs, so those automations work again. **Turning it off also removes the Camera Power sensor, so automations that use it stop working**; switch them to the power switch. The dashboard card stays available and still shows "Camera Off" while the camera is asleep, but its controls do nothing in this mode. The setting applies to every device on the account.

## Stills from the live stream (optional)

Turn on **Settings → Devices & Services → Nanit → Configure → Stills from the live stream** to fill the camera's picture from its live stream. Nanit's cloud currently returns no still picture, so without it the camera's picture in Home Assistant, and anything built on it such as a HomeKit camera tile or a picture card, stays empty ("No Response" in HomeKit) until someone opens the live view.

Even with the option off, the picture comes from Home Assistant's own stream whenever that stream is already running, such as with **Preload camera stream** on. Since that sends nothing to the camera and holds no extra slot, a request for a picture then takes a new frame once the last picture is about a minute old instead of ten. That request still gets the previous picture, and the new one is there for the next, so a one-off snapshot or notification with nothing else asking can get a picture that is hours old. When that stream isn't running, nothing is taken. Home Assistant preloads the stream only when it starts, and the integration lets go of that stream whenever the camera goes to sleep or wakes up and when the integration reloads. After that the picture stays as it is until Home Assistant restarts or a viewer opens Home Assistant's own stream again (a WebRTC or HomeKit live view does not).

How it works:

- When something asks for a picture, the cloud has none, and the last picture is more than about 10 minutes old, Home Assistant starts the camera's stream briefly and keeps a single frame. While Home Assistant's own stream is already running, a frame is read from it instead once the picture is about a minute old, as above. Until that frame arrives, the previous picture (or none) is shown.
- Nothing is taken while the camera is asleep or unreachable. If stills keep failing, Home Assistant retries less often, up to once an hour, and logs one warning.
- It is off by default, and it changes nothing while the cloud picture works. It works in read-only mode, since it only watches.

What it costs:

- The camera keeps streaming for about 20 minutes after each still. Something that keeps asking for a picture, like HomeKit or a dashboard that is always on screen, therefore keeps the camera streaming all the time.
- While it streams, it holds one of the camera's stream slots (it allows about two), so one fewer phone can watch live in the Nanit app.
- It needs FFmpeg. Home Assistant OS and Container include it. On a Core install without FFmpeg, nothing is sent to the camera and one warning is logged. Install FFmpeg, then restart Home Assistant. Without it, Home Assistant's FFmpeg integration, which Nanit depends on, also logs an error at startup, whether or not this option is on.

The setting applies to every camera on the account, and changing it reloads the integration.

## The camera's own WebRTC stream (optional)

Turn on **Settings → Devices & Services → Nanit → Configure → Camera's own WebRTC stream** to have browsers play the camera's own WebRTC stream, the one Nanit's apps and Nanit Homes use, straight from the camera over your network. It starts in about a second, at 1080p and 10 frames a second with audio. The video and audio go directly from the camera to the browser, through neither Home Assistant nor the Nanit cloud. Setting up each view does go through Nanit's cloud relay, the same connection the integration already uses for control, so it needs the internet.

How it works:

- The camera sends H.264 only, so the browser has to support it. Chrome, Edge and Safari do. A browser that doesn't (some Linux Chromium builds, or Firefox until it has downloaded its H.264 plugin) gets the regular stream. The Home Assistant phone apps haven't been tested.
- Each open view is its own connection to the camera. It works whether the camera's regular stream is on the local route or the cloud one.
- Home Assistant still offers its regular stream (HLS) alongside, and the player falls back to it if the WebRTC connection can't be made. Current Home Assistant versions start both at once and switch to WebRTC when it plays.
- Nanit offers it only on newer cameras and firmware. What an older camera does with it hasn't been seen. If it refuses or doesn't answer, Home Assistant gives up on each view after about 5 seconds while the regular stream keeps playing. A refusal is logged once. Leave the option off for such a camera.

What it costs:

- The device showing the camera has to reach the camera's address directly, so it's meant for viewing at home. Away from home, or with the camera on a separate network or VLAN your phone can't reach, the player falls back to the regular stream after its connection attempts fail.
- Each open view holds one of the camera's two stream slots for as long as it's open, the same way a watching Nanit Home or the Nanit app does. Homes and these views are never turned away, but Home Assistant's own stream can be. With both slots taken (two views, or one view and a watching Home or app), the camera refuses Home Assistant's request to start a local stream, and Home Assistant falls back to the cloud stream for the regular player, stills and recording. That cloud stream has played with both Homes watching. Whether it plays with only these views open hasn't been tested. With local streaming, that refusal is logged and doesn't grow its backoff. A view left open across a Home Assistant restart isn't known to the restarted Home Assistant, so a refusal it causes does count.
- It is off by default.

The setting applies to every camera on the account, and changing it reloads the integration.

## Dashboard Card

A companion Lovelace card is **bundled with the integration** — no HACS frontend dependencies or manual JS installation required. After setup, the card appears in your card picker automatically.

**To add it:** Open any dashboard → **Add Card** → search for **Nanit** → select your camera.

The card provides:
- Live camera stream with loading indicator
- Temperature & humidity overlays, with optional semantic entity overrides for the displayed sensors
- Motion & sound activity indicators
- Optional baby name and connectivity status display
- Header power button (can be hidden in card settings)
- Night light slider (drag to adjust brightness, 0% = off; can be hidden in card settings)
- Sound machine controls with icon-based track selection (can be hidden in card settings)
- Volume slider
- The brightness slider is locked while the night light is off, so a stray touch can't turn it on
- Network info popup (WiFi name, frequency, signal strength)

Optional sensor overrides can be set in the visual editor or YAML when you want the overlay to display another Home Assistant sensor instead of the Nanit-discovered sensor:

```yaml
type: custom:nanit-card
camera_entity_id: camera.nursery
temperature_entity_id: sensor.nursery_temperature
humidity_entity_id: sensor.nursery_humidity
```

> [!NOTE]
> If your Lovelace is in **YAML mode**, add the resource manually:
> ```yaml
> resources:
>   - url: /nanit-card/nanit-card.js
>     type: module
> ```

## Actions

Four actions add a diaper change, bottle, nursing or pumping session to a baby's Care Logs: see [Add to Care Logs from Home Assistant](#add-to-care-logs-from-home-assistant). One more is for the camera's stream:

**`nanit.reset_stream`** targets a Nanit camera entity and discards Home Assistant's cached camera stream, so the next viewer gets a freshly negotiated stream from the Nanit cloud. The bundled dashboard card calls it automatically when it detects a stalled stream, and it is useful in automations or scripts when a stream shows a stale or frozen picture. It has no parameters beyond the target.

```yaml
action: nanit.reset_stream
target:
  entity_id: camera.nursery
```

## Data updates

How each piece of data reaches Home Assistant:

- **Camera sensors** (temperature, humidity, night light, connectivity) arrive as push updates over the camera's WebSocket, so they update in real time.
- **Motion and sound events** come from the Nanit cloud API, polled every 30 seconds.
- **Sleep state** comes from the Nanit app's activity timeline, polled every 5 minutes. Nanit adds each sleep event some minutes after it happens (see [Sleep state](#sleep-state)).
- **Network diagnostics** (WiFi details) are polled every 5 minutes.
- **Care Logs** are polled every 5 minutes. The first poll after setup looks back 7 days for the last entry of each type; later polls fetch the last 24 hours, or since midnight if that is longer. A poll looks back 7 days again after more than 24 hours without a successful one, and when it notices that sleep tracking has returned after a lapse (see [Sleep](#sleep)). While the device list last showed no sleep tracking for a baby, that baby's poll first reads the list again if its last read was over an hour ago. With the WiFi sensors enabled, their poll usually keeps it newer than that. The sleep sensors use the same polls. The care log calendar fetches the range it is asked for, from 24 hours before it, in requests of up to 90 days that each ask for up to 25 hours past their part of the range (but not past an hour from now, unless that part reaches further), and keeps the answer for up to 5 minutes.
- **Sound & Light state** (power, sound, light, volume) arrives as push updates over the speaker's WebSocket, local or relay. A light 30 second poll reconciles state and refreshes battery and WiFi diagnostics. The firmware version is requested with the poll until known, then left alone.
- **Video** streams on demand when a viewer opens the camera: straight from the camera over your network with [local streaming](#local-streaming), or through the Nanit cloud over RTMPS.

## Local connection

The Sound & Light Machine is controlled over your network when it can be. It is discovered on the LAN automatically (mDNS), and the local connection is preferred whenever the speaker is reachable, with the cloud relay as fallback. If discovery doesn't find a machine that's paired with a baby, set its IP under **Settings → Devices & Services → Nanit → Configure → Sound & Light IP address**, which takes precedence over discovery.

The camera is always controlled through Nanit's relay. Current camera firmware doesn't accept the integration on its local port, so there is no camera IP option.

One thing worth knowing: the speaker accepts a single local client at a time. If the Nanit phone app on the same network holds the local slot, the integration uses the cloud relay and takes the local slot back automatically when it frees up.

## Local streaming

Local streaming is on by default, unless Home Assistant's go2rtc uses an external server (see below). When someone opens the camera, Home Assistant asks the camera to send its video and audio straight to Home Assistant over your network, instead of through the Nanit cloud. Control still goes through Nanit's relay as before. The video is encrypted (RTMPS, with a certificate Home Assistant creates for itself), which keeps it from being read on your network but doesn't authenticate either end. Home Assistant re-serves it to its own players, so the live view, WebRTC and HLS all work the same.

The camera has to be able to reach Home Assistant on TCP port 1935. Home Assistant only accepts connections on it from local addresses (private, link-local or loopback), so even a host with a public IPv6 address doesn't take them from the internet.

On Home Assistant OS there is nothing to do. On Container or Core with host networking, allow TCP 1935 if the host runs a firewall (firewalld, ufw), for example `sudo firewall-cmd --permanent --add-port=1935/tcp && sudo firewall-cmd --reload`. With Docker bridge networking, publish the port (`-p 1935:1935`) and set **Advertised address** to the host's LAN IP in the options. If the camera is on another network or VLAN, allow it to reach Home Assistant on TCP 1935 in your router. If Home Assistant has its own address on the camera's network, set **Advertised address** to that address instead.

If the camera can't reach Home Assistant, nothing breaks: the integration falls back to the cloud stream. After two misses in a row it pauses local streaming, retries it automatically once a day, and shows a repair in **Settings → System → Repairs** with the exact address the camera was given and a button to retry once you've fixed it.

**Settings → Devices & Services → Nanit → Configure → Local streaming** turns it off, changes the port, or sets the advertised address. If the port is taken, the next few ports are tried automatically unless an advertised address is set. With more than one Nanit account, the first one to start sets the port for all of them.

Good to know:

- The camera only streams to a few Nanit apps or devices at a time (two in testing), and Home Assistant counts as one. When other apps already use them all, Home Assistant falls back to the cloud stream and tries local again later, waiting longer each time the camera is still busy, up to six hours.
- In testing, Nanit's cloud stream kept playing even while the camera refused Home Assistant's own stream for being busy. When Home Assistant falls back to it, or moves back to local, the Nanit card reloads its player right away, and keeps its loader up meanwhile instead of showing the player's error, so the first view isn't left on an error. The camera entity's `stream_route` attribute says which one a new view gets (`local` or `cloud`).
- The camera keeps sending video to Home Assistant until it's told to stop, so Home Assistant stops it about two minutes after the last viewer leaves. Opening the camera again starts it again within a few seconds.
- If your go2rtc server's URL (`go2rtc: url:` in your configuration) isn't `localhost` or a loopback address, it can't reach the local stream, so WebRTC would fall back to HLS. Local streaming therefore starts off on those setups. You can still turn it on in the options.
- A camera that falls back to the cloud tries local again when the wait is over, even while it's being watched, preloaded, or asked for stills. Home Assistant first tells the camera to stop its own cloud stream, which would otherwise hold one of the camera's slots. While someone's watching, the stream only moves once the camera is actually streaming locally. If it doesn't get there, the stream stays on the cloud and Home Assistant tries again later.
- Without the camera's own WebRTC stream (see above), Home Assistant offers WebRTC only while a camera is on the local stream, because go2rtc crashes on Nanit's cloud stream ([AlexxIT/go2rtc#2061](https://github.com/AlexxIT/go2rtc/issues/2061)) and takes WebRTC down for every camera. So a camera that's on the cloud stream plays over HLS, and that includes local streaming being turned off or paused, and setups where it starts off because go2rtc uses an external server. When a camera falls back to the cloud, or local streaming pauses, its open WebRTC views are closed and the Nanit card reloads its player over HLS. On Home Assistant before 2026.8.3 they aren't closed, so the picture freezes until the card notices, about 8 seconds or more. A camera dialog left open across that may need reopening. With the camera's own WebRTC stream on, its WebRTC views keep playing across a fallback and a move back to local, since they never used Home Assistant's stream.
- Reloading the integration ends that wait, so local is tried again on the next view. It also ends the pause after two misses in a row, as the repair's retry button does. Restarting Home Assistant keeps the pause.

## Troubleshooting

| Problem | Solution |
|---------|----------|
| MFA code rejected | Codes expire fast — use the latest one. |
| Stream not playing | Verify HA can reach `rtmps://media-secured.nanit.com`. The Stream integration is pulled in automatically; on installs without `default_config:` an older version left it out, and the picture silently fell back to still images. |
| Local streaming not used | Check **Settings → System → Repairs** for a Nanit repair, which names the address the camera was told to use. Allow TCP 1935 to Home Assistant in the host firewall or your router. In a container or with a second network, you may also need the advertised address. See [Local streaming](#local-streaming). |
| Local streaming keeps getting declined with nothing else streaming | The camera can get stuck refusing new streams even when nothing else is watching. To confirm, turn on **Enable debug logging** from the integration's menu. A stuck camera answers `403 Forbidden: Number of Mobile App connections above limit` with no other Nanit app or device in use. Unplug it for about 30 seconds and plug it back in. |
| FFmpeg error at startup (Home Assistant Core) | Nanit depends on Home Assistant's FFmpeg integration (for stills from the live stream), which logs an error at startup when no ffmpeg binary is installed, whether or not that option is on. Install FFmpeg and restart Home Assistant. Home Assistant OS and Container include it. |
| Stream frozen or stale | Run the `nanit.reset_stream` action on the camera entity (the dashboard card does this automatically when it detects a stall). |
| Sensors unavailable | WebSocket reconnects automatically. Try reloading the integration if it persists. |
| Temperature or humidity shows unknown (`--` on the card) | The camera isn't reporting a reading. The Nanit app shows dashes for it too. |
| Sound & Light not using the local connection | Check that it's on the same network as HA, or set its IP in the options. The Nanit app on the same network can hold the speaker's only local slot. |
| Re-authentication required | Session expired — click the notification to re-enter credentials. |
| Warning that part of Nanit's list of babies could not be read | An entry in the list couldn't be read when the integration started, so it removed no device that has left your Nanit account. Reload the integration to read the list again. If you've confirmed in the Nanit app that a device is gone, you can also remove it from its Home Assistant device page. |
| Other issues | Check **Settings → System → Logs** (filter for `nanit`) or download diagnostics from the integration page. |

## Known limitations

- Authentication, motion/sound events and camera control always require the Nanit cloud, so there is no fully offline mode. Video stays on your network with [local streaming](#local-streaming).
- Motion and sound detection is polled every 30 seconds (up to ~30s delay).
- Without local streaming, live video requires your HA instance to reach `rtmps://media-secured.nanit.com`.

## Removing the integration

1. Go to **Settings → Devices & Services → Nanit**, open the three dot menu on the entry, and choose **Delete**. This removes all Nanit devices and entities and deletes the stored account tokens.
2. If you installed through HACS, also remove the repository there: **HACS → Nanit → three dot menu → Remove**, then restart Home Assistant.

The integration keeps no other state on disk. If you use the bundled dashboard card in YAML mode, remove its resource entry as well. Care log statistics, if the import was on, stay in the recorder until you delete them: restart Home Assistant after removing the integration, then delete them in **Developer tools → Statistics** (see [Care log statistics](#care-log-statistics)).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and PR workflow.

## License

[MIT](LICENSE)

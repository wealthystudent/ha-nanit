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

<!-- ha-marketplace:exclude-start -->
## Installation

Nanit isn't in the Marketplace catalog yet, so you add it as a custom repository. The button below does that for you: it opens Nanit in the Marketplace on Home Assistant 2026.11 and later, and in HACS before that. Or follow the steps for your version.

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=wealthystudent&repository=ha-nanit&category=integration)

### Marketplace (Home Assistant 2026.11 and later)

1. Go to **Settings → Marketplace** and select **Add from link** in the upper right corner.
2. Enter `wealthystudent/ha-nanit` and select **Add**. The Marketplace asks you to connect GitHub first if you haven't yet.
3. Open **Nanit** and select **Install**. The setup page opens when it's done, or a repair asks you to restart Home Assistant first.

If you installed Nanit with HACS, the Marketplace takes it over when you update to 2026.11, so there's nothing to do.

### HACS (Home Assistant 2026.10 and earlier)

1. Open **HACS → ⋮ → Custom repositories**.
2. Add `https://github.com/wealthystudent/ha-nanit` as **Integration**.
3. Install **Nanit**, then restart Home Assistant.

### Manual

1. Download `nanit.zip` from the [latest release](https://github.com/wealthystudent/ha-nanit/releases/latest).
2. Extract it into `config/custom_components/nanit/` in your Home Assistant configuration directory.
3. Restart Home Assistant.

Use the release zip, not a copy of the repository: the source on `main` carries a placeholder version that release builds replace.

<!-- ha-marketplace:exclude-end -->

## Setup

1. Go to **Settings → Devices & Services → Add Integration → Nanit**.
2. Enter your Nanit email and password.
3. If Nanit asks for a verification code, enter the one it sends you (use the latest one, since they expire quickly).
4. Done — all devices on your account (cameras and Sound & Light Machines) are discovered automatically.

A Sound & Light Machine that isn't paired to any baby in the Nanit app is picked up too, as its own device named after the machine. That includes one set up only in the **Nanit Sound + Light** app (the standard Nanit app no longer lets you pair a Sound & Light Machine), even on an account with no baby or camera. This is new, so please open an issue if one shows up but doesn't respond.

If a machine still isn't found, add it by hand under **Settings → Devices & Services → Nanit → Configure → Add Sound & Light Machine by ID**. The ID is the part after `Nanit-` in the machine's network name (for example `L151ABC1234567`, shown in your router's client list), and the IP address is optional. To remove it again, delete its device on the device page. A machine you added by hand that is later found automatically stays one device.

A camera, a baby or a Sound & Light Machine paired to a baby that you add to the Nanit account later shows up within about 5 minutes, without a reload. A machine paired to no baby shows up within about an hour, or at once if you reload. A baby that gets a camera later keeps its care log sensors and calendar apart from the camera until the next reload or restart, and a machine you pair to a baby later stays where it was until then too.

## What you get

**Per camera:**
- 📷 Live camera stream (RTMPS)
- 🌡️ Temperature & humidity sensors
- ☀️ Illuminance (light level) sensor, disabled by default
- 👁️ Motion & sound detection, and a notification event for each new alert from Nanit (see [Notifications](#notifications))
- 💡 Night light (a dimmable light)
- 🔌 Camera power switch, which puts the camera to sleep and wakes it (`camera.turn_off` and `camera.turn_on` do the same)
- 🎵 Sound machine: the camera's built-in white noise, with play/stop, track and volume
- 🔄 Restart button (see [Restarting the camera](#restarting-the-camera))
- 📶 WiFi name, signal strength and frequency, and a connectivity sensor (diagnostic; connectivity is disabled by default)
- 🫁 Breathing rate, breathing and breathing alert with Nanit Breathing Wear, read only and disabled by default (see [Breathing monitoring](#breathing-monitoring))
- 🍼 Care Logs: last diaper change, feeding and pumping, plus today's diaper and feeding counts, bottle and pumped volume, and nursing time, a calendar of the logged entries, and, when switched on, hourly long-term statistics for charts (see [Care Logs](#care-logs))
- ℹ️ Firmware and hardware version on the camera's device page

**Sound & Light Machine** (works standalone or paired with a camera):
- Power and sound switches
- A color light with brightness
- Sound track selector and volume
- Temperature & humidity sensors
- Battery level (in five steps, shown as 10, 25, 50, 75 or 90%) & charging status
- Connectivity and connection mode, local or cloud (diagnostic)
- Firmware version (diagnostic)
- WiFi signal strength (diagnostic, disabled by default)
- Clock display switch & clock brightness

Some entities are disabled by default. Enable them in **Settings → Devices & Services → Nanit → Entities**.

> Coming from [nanit-sound-light](https://github.com/com6056/nanit-sound-light)? That integration has merged into this one. Its [migration guide](https://github.com/com6056/nanit-sound-light/blob/main/MIGRATION.md) maps every entity id.

## Notifications

The Motion and Sound sensors and the Notification event come from the alerts Nanit sends the app for each baby, which the integration reads from the Nanit cloud every 30 seconds.

- **Motion** and **Sound** turn on when Nanit sent a motion or sound alert in the last 5 minutes.
- **Notification** (such as `event.nursery_notification`) fires once for each new alert. Its event type is `motion`, `sound`, `temperature` or `humidity`, or `other` for any other kind, with Nanit's own name for it in the `nanit_type` attribute (such as `BABY_STANDING`). It carries nothing else: no baby, camera or account details.

Nanit only creates an alert of a kind that is switched on in the Nanit app's notification settings for that baby. With motion or sound alerts switched off there, the sensors stay off and the event doesn't fire for them.

A few limits to know about:

- Alerts arrive up to about 30 seconds late.
- Alerts Nanit sent while Home Assistant was off, or before the first poll after a restart or reload, don't fire. So an alert never fires twice after a restart.
- Several alerts of the same kind in one poll fire one event.
- An alert that is more than 5 minutes old by Home Assistant's clock when it is first seen doesn't fire. The Motion and Sound sensors compare the same clocks, so a Home Assistant clock that is ahead by minutes hides both, and one that is behind keeps the sensors on longer.
- Each poll reads Nanit's 20 newest alerts, so more than 20 within 30 seconds would drop some.
- Only motion and sound alerts are confirmed with this integration so far. `temperature` and `humidity` are the names other Nanit projects use for those alerts. Others (standing, left the bed, alert zone, breathing, camera offline) are reported by other projects but not confirmed, so they fire as `other`. If one shows up for you, please open an issue with its `nanit_type`.

To act on an alert, trigger on the event entity changing, but not on it going to or coming back from unavailable, and check the event type:

```yaml
triggers:
  - trigger: state
    entity_id: event.nursery_notification
    not_from: unavailable
    not_to: unavailable
conditions:
  - condition: state
    entity_id: event.nursery_notification
    attribute: event_type
    state: sound
actions:
  - action: light.turn_on
    target:
      entity_id: light.hallway
```

For a kind that fires as `other`, check `nanit_type` instead, with `attribute: nanit_type` and `state: BABY_STANDING`.

On Home Assistant 2026.4 and later, the automation editor's **Event received** trigger does the same in one step: pick the Notification entity and the event types to act on.

## Care Logs

The diaper changes, bottles, nursing and pumping sessions you log in the Nanit app's Care Logs show up as sensors for each baby: on the baby's camera device when that camera is set up, and otherwise on their own, named after the baby (such as "Spare room last diaper change"). A baby without a camera gets them too, once at least one camera or Sound & Light Machine on the account has set up. The sensors belong to the baby and to the sign-in: two sign-ins that see the same baby each get their own set, and a camera moved to another baby doesn't carry the first baby's sensors over. On startup or reload, if Nanit returns a complete, non-empty list of babies, the integration removes the care log sensors of babies no longer on that list, once every listed baby's own sensors are registered. Calendars follow the same rule separately. Care Logs don't need an Insights plan; Nanit offers them to Owner and Admin accounts. Naps, solids and medications aren't exposed yet.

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

The sensors are read-only: entries are added, changed and deleted in the Nanit app. A change to an entry from the last 24 hours, including one logged after the fact, shows up within 5 minutes. A change to an entry from the last 7 days shows up after the integration next reloads. If the account has no Care Logs from the last 7 days when the sensors are first added, they are added disabled. Enable them under **Settings → Devices & Services → Nanit → Entities** once you start logging. If Nanit can't be reached for them when the integration starts, the sensors are added enabled, show unavailable, and fill in at the first poll that succeeds. If Nanit refuses a request for a baby's Care Logs (HTTP 403, for example for an account whose role can't read them), the sensors show unavailable and the integration asks again once an hour instead of every 5 minutes, or at once when it reloads. If Nanit asks it to slow down (HTTP 429), it asks nothing for as long as Nanit asks, at least 5 minutes and at most 24 hours (15 minutes when Nanit gives no wait it can read); during a wait of more than an hour the sensors check once an hour whether it is over. Either answer holds back every request for that baby's Care Logs on that sign-in, the sensors', the calendar's and the statistics import's alike, whichever of them got it.

A few limits to know about:

- After a restart or reload, the sensors look back only 7 days. A "last" sensor whose entry is older than that shows unknown until you log a newer one.
- A nursing session counts toward the day it started, even when it runs past midnight.
- The "today" sensors start again at the first poll after midnight, so up to 5 minutes late.
- An entry dated up to an hour in the future already counts.
- The "today" sensors don't record long-term statistics: theirs would run low whenever an entry is logged after midnight for the day before. For charts over time, use the [care log statistics](#care-log-statistics).

Like any sensor, these are kept in Home Assistant's history, visible to everyone who can use your Home Assistant, and available to voice assistants you expose them to.

**Settings → Devices & Services → Nanit → Configure → Care logs** has two choices: **Save diaper, feeding and pumping totals for long-term charts**, for the [care log statistics](#care-log-statistics), and **Show notes and who logged each entry**, for the [care log calendar](#care-log-calendar). Both are off until you turn them on, and setup doesn't ask about them. Changing either reloads the integration.

### Care log calendar

Each baby gets a read-only **Care log** calendar, on the camera's device (a baby without a camera gets one of its own, named after the baby). It shows the diaper changes, bottles, nursing and pumping sessions logged in the app, and any other kind of entry by its name. Sleep entries are not shown yet.

- Each event's title is the kind and its main number, such as "Bottle, 30 mL" or "Nursing, 15 min". Volumes follow your unit system. The description has the rest: each side's minutes or amounts, and when the entry was logged.
- Nursing runs for both sides' minutes together and pumping for its duration. A diaper change, a bottle, or an entry without a length is shown as a one-minute event from the moment it happened, cut short at midnight so it stays on its day, and just before the clocks go back. A range includes it when it happened inside the range. A session that crosses a backward clock change and is shorter than the amount the clocks go back would end before it started on the clock, which Home Assistant rejects, so it is shown the same way, with its real length still in its title (for pumping and other kinds, in its description).
- Entries are fetched from Nanit when the calendar is opened or asked for a range, and kept in memory for up to 5 minutes, then dropped. Nothing is stored. A range of more than 25,000 entries is shown but not kept. Depending on the Home Assistant version, an open calendar view refreshes at each Care Logs poll, or only when you change the view or reload the page; an answer fetched less than 5 minutes earlier can be reused for it. If Nanit can't be reached, the calendar shows an error for that range. After Nanit refuses or throttles a request for the baby's Care Logs, the calendar shows that error without asking Nanit until the wait described above for the sensors is over. After a refusal it also stops showing what it kept or was still fetching. While Nanit throttles, an answer fetched less than 5 minutes earlier is still shown.
- Nanit finds entries by when they started, so the calendar also asks for the 24 hours before the range, to catch a session that began earlier. A session that began more than 24 hours earlier can be missed. Nothing before 2014 or more than a year ahead is asked for, so a range outside those dates is empty.
- The calendar never has a current event: its state is always off, so nothing from an entry reaches Home Assistant's history that way.

With **Show notes and who logged each entry** on (it is off by default), each event's description also shows its note and "Logged by" the person's name and relation to the baby. Anyone who can read the calendar can see them, automations that use the calendar can copy them, and a voice assistant you expose the calendar to can receive them. On current Home Assistant versions a user needs read permission for the calendar; on 2025.12 any signed-in user can read calendar events. Home Assistant's debug logs and backups can hold copies of what an automation did with them. Home Assistant can also write a calendar answer, notes and names included, to its own log without any automation: with debug logging on for `homeassistant.components.websocket_api`, it logs every message it sends to an open calendar view, and when a browser can't keep up it logs an error that includes the last message waiting to be sent. Check the log before you share it. Even when this is off, the calendar shows care routines, times and amounts. Changing the choice reloads the integration and drops everything the calendar kept in memory.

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
- About 5 minutes after each hour, the import reads the last 25 hours from Nanit, so a new entry is on the chart soon after its hour ends. Once a day, after every restart or reload, and after Home Assistant was off for more than a day, it reads the whole history instead, one request per 90 days: from 30 days before the earlier of the baby's birth date and the date the baby was added to Nanit, or three years back when Nanit gives neither. An edit to an older entry shows after that read. If that read fails, or its two reads disagree, the next one waits 3 hours, and the hourly reads go on meanwhile. After Home Assistant was off for more than a day, entries from before the last 25 hours then show once that read succeeds. That read also reaches back to the first hour already stored, if that is earlier, so every stored hour is checked. If Home Assistant's clock goes back, the import waits until it has caught up with the hours already stored.
- Anything that would lower a number (a deleted entry, a smaller amount, an entry moved to another hour) is written only after a second read (with one exception after a reload, below), at least 5 minutes later, agrees with the first on every entry. When the two don't agree, nothing is written for that baby until a later read. A read that holds a row Nanit sent in a form the integration can't use, or a diaper, feeding or pumping entry dated outside the range asked for, can't confirm such a change. Bottle feeds, nursing sessions and pumping sessions still count when a volume or duration can't be used. Only that measurement is left out of the totals, as on the care log sensors, and it counts again once Nanit sends a usable one. If leaving it out lowers a stored hour, the second-read rule above applies.
- An entry moved from before the last 25 hours into them counts twice until the next read of the whole history that succeeds.
- Writes aren't read back from the recorder. A write that is lost, or that the recorder applies late, is put right by the next read of the whole history. When the integration reloads while a database backup still holds back the import's last write, a number can also go down after one read instead of two until the next read of the whole history.
- Requests wait out Nanit's refusals and slow-downs as the sensors' do (see above). Nothing is read or written while the recorder isn't recording, for example after the `recorder.disable` action, or while polling is turned off in the entry's system options.

Two Nanit sign-ins in this Home Assistant that see the same baby share one set of statistics, written by one of them: of the sign-ins with the import on that have read the baby's care logs, the one added to Home Assistant first. If that one is removed, turned off or fails to start, or Nanit keeps refusing it (it is still refused when it asks again 3 hours or more after the first refusal), the other carries on the same statistics, unless Nanit keeps refusing it too, and from its next read of the whole history they follow what that account reads from Nanit. Once Nanit lets the first one in again, it takes its turn back. A shorter refusal or a slow-down doesn't hand over.

Privacy and control:

- The statistics show care routines, times and amounts to anyone who can read statistics in this Home Assistant. The recorder's include and exclude settings don't apply to them, and they stay until you delete them.
- Each baby adds up to 18 rows per hour from its first entry on: roughly 160,000 rows and 11 MB of database for a year.
- Turning **Save diaper, feeding and pumping totals for long-term charts** off stops the import and keeps what was already imported. With another Nanit sign-in that sees the baby and has the import on, that one carries on.
- To delete them for good, in this order: turn the import off on every Nanit sign-in that sees the baby, restart Home Assistant, then in **Developer tools → Statistics** search for the baby's name, select the statistics and choose **Delete selected statistics**. The restart makes sure no write of the import is still on its way to the recorder.
- With debug logging turned on for Home Assistant's recorder, the log shows each write in full: the statistic names with the baby's name, the ids, and every hour's numbers (never notes or caregiver names). Check such a log before you share it.

## Breathing monitoring

> **Not a medical device.** These entities copy what the camera reports during a Breathing Wear session. They are not a safety alarm and don't replace the Nanit app's alerts. Keep the Nanit app's breathing alerts on and rely on them. Home Assistant, your network or Nanit's cloud can fail or lag without warning, and the integration doesn't check that its readings match the app.

With Nanit Breathing Wear on the baby and breathing monitoring started in the Nanit app, the camera reports a status every 4 to 5 seconds. Each camera gets three entities from it, disabled by default since they stay unavailable without the wear. Enable them in **Settings → Devices & Services → Nanit → Entities**.

- **Breathing rate**: breaths per minute, as the app shows it. Unknown while the camera has no reading yet.
- **Breathing**: what the camera sees, such as `normal`, `wiggling`, `no_breathing`, `low_bpm`, `high_bpm` or `baby_not_in_bed`.
- **Breathing alert**: `Red alert` while the camera's alert level is red, the level the app treats as a breathing alert, and `No red alert` otherwise. Yellow counts as `No red alert`.

Good to know:

- They are only available while a session is running and its last status is under 20 seconds old. They go unavailable when the session ends or pauses, when the camera stops reporting, and when Home Assistant loses the camera. Unavailable means Home Assistant can't tell, not that all is well.
- Home Assistant only reads. Start and stop sessions in the Nanit app. When Home Assistant connects or reconnects, it asks the camera once for a session that's already running.
- The status format was decoded from the camera's messages by other projects ([AlexAbraham1/ha-nanit](https://github.com/AlexAbraham1/ha-nanit) and [eyalmichon/nanit-bridge](https://github.com/eyalmichon/nanit-bridge)). Only the breathing rate has been compared with the app, so the other values may not match what the app shows in every case.
- Diagnostics leave the breathing reading out, and the breathing rate keeps no long-term statistics. Home Assistant's recorder still keeps its normal history (10 days by default); exclude the three entities in the recorder settings to keep none.
- Not tested yet with a camera in this integration. Please open an issue if the values don't match the app. If the app ever shows yellow or red, note whether the three entities stayed available and, with **Enable debug logging** on from the integration's menu, the last `Breathing session state` line in the log: the entities only show values while the session state is `running`.

## Restarting the camera

Each camera has a **Restart camera** button in its device's Configuration section. It sends the same restart as **Settings → camera → Advanced → Reboot camera** in the Nanit app. The camera goes offline while it restarts, and the app allows it about two minutes to come back.

- A second press within two minutes is refused, so the camera isn't restarted again while it's coming back.
- The press waits up to 10 seconds for an answer and shows an error if the camera refuses. A camera can restart without answering. In one test no answer came back from a Pro, which stopped streaming about 20 seconds after the press and was back about 90 seconds after it. Home Assistant doesn't wait to see the camera come back.
- It goes through Nanit's cloud connection, which Home Assistant always uses for the camera. The Nanit app only offers it while it's connected to the camera on your network.
- The Nanit app only shows this option on second-generation cameras and later, so a first-generation camera may ignore or refuse it.
- Don't put it on a schedule. The app sends it with its "force" flag set, which may also restart a camera in the middle of a firmware update.

## Read-only mode (optional)

Turn on **Read-only mode** during setup, or later under **Settings → Devices & Services → Nanit → Configure → Read-only mode**, if Home Assistant should only *watch*. It gives Home Assistant no control over device settings:

- You keep every sensor: the camera stream, temperature, humidity and light level, motion and sound detection, breathing monitoring, the notification event, the Sound & Light Machine's temperature, humidity and battery, the diagnostic sensors, the Care Logs sensors and calendar, and the care log statistics if they are switched on. (Viewing the stream still asks the camera to stream, as it always does.)
- There are no switches, buttons, lights, numbers, selects or media players. Nothing in Home Assistant (dashboards, automations, scripts or a voice assistant) can put the camera to sleep, restart it, change the night light or volume, or control a Sound & Light Machine.
- The camera has no on/off. A direct `camera.turn_off` or `camera.turn_on` call is refused.
- A read-only **Camera Power** binary sensor (on = awake, off = asleep) takes the place of the power switch, so you can still see, and automate on, whether the camera is asleep. It exists only in this mode.

Turning it on removes the control entities, so **automations and scripts that use them stop working** while it's on. Turning it off brings them back with the same names and entity IDs, so those automations work again. **Turning it off also removes the Camera Power sensor, so automations that use it stop working**; switch them to the power switch. The dashboard card stays available and still shows "Camera Off" while the camera is asleep, and hides its power button, night light and sound machine controls in this mode. The setting applies to every device on the account.

## Stills from the live stream (optional)

Turn on **Settings → Devices & Services → Nanit → Configure → Stills from the live stream** to fill the camera's picture from its live stream. Nanit's cloud currently returns no still picture, so without it the camera's picture in Home Assistant, and anything built on it such as a HomeKit camera tile or a picture card, stays empty ("No Response" in HomeKit) until someone opens the live view.

Even with the option off, the picture comes from Home Assistant's own stream whenever that stream is already running, such as with **Preload camera stream** on. Since that sends nothing to the camera and holds no extra slot, a request for a picture then takes a new frame once the last picture is about a minute old instead of ten. That request still gets the previous picture, and the new one is there for the next, so a one-off snapshot or notification with nothing else asking can get a picture that is hours old. When that stream isn't running, nothing is taken. Home Assistant preloads the stream only when it starts, and the integration lets go of that stream whenever the camera goes to sleep or wakes up and when the integration reloads. After that the picture stays as it is until Home Assistant restarts or a viewer opens Home Assistant's own stream again (a WebRTC or HomeKit live view does not).

How it works:

- When something asks for a picture, the cloud has none, and the last picture is more than about 10 minutes old, Home Assistant starts the camera's stream briefly and keeps a single frame. While Home Assistant's own stream is already running, a frame is read from it instead once the picture is about a minute old, as above. Until that frame arrives, the previous picture (or none) is shown.
- Nothing is taken while the camera is asleep or unreachable. If stills keep failing, Home Assistant retries less often, up to once an hour, and logs one warning.
- It is off by default, and it changes nothing while the cloud picture works. It works in read-only mode, since it only watches.

What it costs:

- After each still the camera keeps streaming for about 90 seconds when it streams locally (the default), or about 20 minutes when it streams through the Nanit cloud. Something that keeps asking for a picture, like HomeKit or a dashboard that is always on screen, therefore keeps the camera streaming all the time.
- While it streams, it holds one of the camera's stream slots (it allows about two), so one fewer phone can watch live in the Nanit app.
- It needs FFmpeg. Home Assistant OS and Container include it. On a Core install without FFmpeg, nothing is sent to the camera and one warning is logged. Install FFmpeg, then restart Home Assistant. Without it, Home Assistant's FFmpeg integration, which Nanit depends on, also logs an error at startup, whether or not this option is on.

The setting applies to every camera on the account, and changing it reloads the integration.

## Dashboard Card

A companion Lovelace card is **bundled with the integration** — no HACS frontend dependencies or manual JS installation required. After setup, the card appears in your card picker automatically.

**To add it:** Open any dashboard → **Add Card** → search for **Nanit** → select your camera.

The card finds the camera's other entities through its device, so it keeps working after you rename their entity IDs.

The card provides:
- Live camera stream with loading indicator
- Temperature & humidity overlays, with optional semantic entity overrides for the displayed sensors
- Motion & sound activity indicators
- Optional baby name and connectivity status display
- Header power button (can be hidden in card settings)
- Night light slider (drag to adjust brightness, 0% = off; can be hidden in card settings)
- Camera sound machine controls: play/stop, icon-based track selection and a volume slider (the camera's built-in sound, not a Sound & Light Machine; can be hidden in card settings)
- Network info popup (WiFi name, frequency, signal strength)
- Keyboard and screen reader support: named controls, Enter or Space on the stream and the sensor pills, Escape closes the network popup

Optional sensor overrides can be set in the visual editor or YAML when you want the overlay to display another Home Assistant sensor instead of the Nanit-discovered sensor:

```yaml
type: custom:nanit-card
camera_entity_id: camera.nursery_camera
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

The integration provides one action:

**`nanit.reset_stream`** targets a Nanit camera entity and discards Home Assistant's cached camera stream, so the next viewer gets a fresh stream (local or cloud, as the camera's `stream_route` attribute shows). The bundled dashboard card calls it automatically when its stream stays stalled after it reloads its player, but not while the page is hidden or the card is scrolled out of view. Its resets back off from 45 seconds apart to 15 minutes apart until the stream plays again. It is also useful in automations or scripts when a stream shows a stale or frozen picture. Its one optional field, `skip_if_recent`, skips the reset when the stream started or was reset less than a minute ago. The card sets it, so several open cards can't restart the stream together, while a manual call or an automation without it always resets.

```yaml
action: nanit.reset_stream
target:
  entity_id: camera.nursery_camera
```

## Use cases

- See the nursery's temperature and humidity next to the rest of your home, and get told when it's too warm or too cold.
- Turn on the night light or start the sound machine as part of a bedtime routine, together with your other lights and blinds.
- React to sound or motion in the nursery, such as dimming the hallway lights when the baby stirs.
- Keep an eye on care logs, such as the time since the last feeding, on a dashboard or in a notification.

## Automation examples

The entity IDs below are for a baby named Nursery in the Nanit app. Replace `nursery` with your baby's name, or pick the entities in the automation editor. The examples that control a device don't work in [read-only mode](#read-only-mode-optional).

### Night light on when the baby makes noise at night

Sound is polled from Nanit's cloud, so it can take up to 30 seconds to turn on.

```yaml
automation:
  - alias: "Nursery night light on sound at night"
    triggers:
      - trigger: state
        entity_id: binary_sensor.nursery_sound
        to: "on"
    conditions:
      - condition: time
        after: "19:00:00"
        before: "07:00:00"
    actions:
      - action: light.turn_on
        target:
          entity_id: light.nursery_night_light
        data:
          brightness_pct: 20
```

### Tell me when the nursery is too warm

Set `above` in the unit your Home Assistant shows temperatures in.

```yaml
automation:
  - alias: "Nursery too warm"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.nursery_temperature
        above: 24
        for: "00:10:00"
    actions:
      - action: notify.mobile_app_your_phone  # your phone's notify action
        data:
          message: >-
            The nursery is at {{ trigger.to_state.state }}
            {{ trigger.to_state.attributes.unit_of_measurement }}.
```

### Bedtime: sound machine on, night light dimmed

```yaml
automation:
  - alias: "Nursery bedtime"
    triggers:
      - trigger: time
        at: "19:00:00"
    actions:
      - action: media_player.volume_set
        target:
          entity_id: media_player.nursery_sound_machine
        data:
          volume_level: 0.3
      - action: media_player.media_play
        target:
          entity_id: media_player.nursery_sound_machine
      - action: light.turn_on
        target:
          entity_id: light.nursery_night_light
        data:
          brightness_pct: 10
```

For a Sound & Light Machine, use its entities instead, such as `switch.nursery_sound_light_sound`, `number.nursery_sound_light_volume` and `light.nursery_sound_light_light`.

## Data updates

How each piece of data reaches Home Assistant:

- **Camera sensors** (temperature, humidity, night light, connectivity) arrive as push updates over the camera's WebSocket, so they update in real time.
- **Motion and sound sensors and the notification event** come from the Nanit cloud API, polled every 30 seconds.
- **Breathing** (with Breathing Wear) arrives as push updates over the camera's WebSocket, every 4 to 5 seconds while a session runs.
- **Network diagnostics** (WiFi details) are polled every 5 minutes.
- **Light level and the camera's sound machine** aren't pushed by the camera, so they are asked for over the same WebSocket: light level every 2 minutes, the sound machine every 30 seconds.
- **New devices** come from the same list of babies the network diagnostics poll fetches. Without that poll (an account with no camera set up, or its WiFi sensors disabled), the integration fetches the list itself every 5 minutes. Sound & Light Machines paired to no baby are in no baby's row, so the integration also asks Nanit for the account's machines once an hour. With polling turned off for the entry, it does neither.
- **Care Logs** are polled every 5 minutes. The first poll after setup looks back 7 days for the last entry of each type; later polls fetch the last 24 hours. A poll looks back 7 days again after more than 24 hours without a successful one. The care log calendar fetches the range it is asked for, in pieces of up to 90 days, and keeps the answer for up to 5 minutes.
- **Sound & Light state** (power, sound, light, volume) arrives as push updates over the speaker's WebSocket, local or relay. A light 30 second poll reconciles state and refreshes battery and WiFi diagnostics. The firmware version is requested with the poll until known, then left alone.
- **Video** streams on demand when a viewer opens the camera: straight from the camera over your network with [local streaming](#local-streaming), or through the Nanit cloud over RTMPS.

## Local connection

The Sound & Light Machine is controlled over your network when it can be. It is discovered on the LAN automatically (mDNS), and the local connection is preferred whenever the speaker is reachable, with the cloud relay as fallback. If discovery doesn't find a machine that's paired with a baby, set its IP under **Settings → Devices & Services → Nanit → Configure → Sound & Light IP address**, which takes precedence over discovery. For a machine you added by ID, enter its ID again under **Add Sound & Light Machine by ID** to change its IP. A machine found automatically without a baby has no IP option and relies on discovery.

The camera is always controlled through Nanit's relay. Current camera firmware doesn't accept the integration on its local port, so there is no camera IP option.

One thing worth knowing: the speaker accepts a single local client at a time. If the Nanit phone app on the same network holds the local slot, the integration uses the cloud relay and takes the local slot back automatically when it frees up.

## Local streaming

Local streaming is on by default, unless Home Assistant's go2rtc uses an external server (see below). When someone opens the camera, Home Assistant asks the camera to send its video and audio straight to Home Assistant over your network, instead of through the Nanit cloud. Control still goes through Nanit's relay as before. The video is encrypted (RTMPS, with a certificate Home Assistant creates for itself), which keeps it from being read on your network but doesn't authenticate either end. Home Assistant re-serves it to its own players, so the live view, WebRTC and HLS all work the same.

The camera has to be able to reach Home Assistant on TCP port 1935. Home Assistant only accepts connections on it from local addresses (private, link-local or loopback), so even a host with a public IPv6 address doesn't take them from the internet.

On Home Assistant OS there is nothing to do. On Container or Core with host networking, allow TCP 1935 if the host runs a firewall (firewalld, ufw), for example `sudo firewall-cmd --permanent --add-port=1935/tcp && sudo firewall-cmd --reload`. With Docker bridge networking, publish the port (`-p 1935:1935`) and set **Advertised address** to the host's LAN IP in the options. In some Docker setups (rootless Docker, or its userland proxy, for example for IPv6 when ip6tables is off) connections arrive from Docker's own address, and then Home Assistant can't tell local from internet connections, so don't forward or open port 1935 to the host in your router, IPv6 firewall included. If the camera is on another network or VLAN, allow it to reach Home Assistant on TCP 1935 in your router. If Home Assistant has its own address on the camera's network, set **Advertised address** to that address instead.

If the camera can't reach Home Assistant, nothing breaks: the integration falls back to the cloud stream. After two misses in a row it pauses local streaming, retries it automatically once a day, and shows a repair in **Settings → System → Repairs** with the exact address the camera was given and a button to retry once you've fixed it.

**Settings → Devices & Services → Nanit → Configure → Local streaming** turns it off, changes the port, or sets the advertised address. If the port is taken, the next few ports are tried automatically unless an advertised address is set. With more than one Nanit account, the first one to start sets the port for all of them.

Good to know:

- The camera only streams to a few Nanit apps or devices at a time (two in testing), and Home Assistant counts as one. When other apps already use them all, Home Assistant falls back to the cloud stream and tries local again later, waiting longer each time the camera is still busy, up to six hours.
- In testing, Nanit's cloud stream kept playing even while the camera refused Home Assistant's own stream for being busy. When Home Assistant falls back to it, or moves back to local, the Nanit card reloads its player right away, and keeps its loader up meanwhile instead of showing the player's error, so the first view isn't left on an error. The camera entity's `stream_route` attribute says which one a new view gets (`local` or `cloud`).
- The camera keeps sending video to Home Assistant until it's told to stop, so Home Assistant stops it about two minutes after the last viewer leaves, and when the integration is reloaded, turned off or removed. Opening the camera again starts it again within a few seconds.
- If your go2rtc server's URL (`go2rtc: url:` in your configuration) isn't `localhost` or a loopback address, it can't reach the local stream, so WebRTC would fall back to HLS. Local streaming therefore starts off on those setups. You can still turn it on in the options.
- A camera that falls back to the cloud tries local again when the wait is over, even while it's being watched, preloaded, or asked for stills. Home Assistant first tells the camera to stop its own cloud stream, which would otherwise hold one of the camera's slots. While someone's watching, the stream only moves once the camera is actually streaming locally. If it doesn't get there, the stream stays on the cloud and Home Assistant tries again later.
- Home Assistant offers WebRTC only while a camera is on the local stream, because go2rtc crashes on Nanit's cloud stream ([AlexxIT/go2rtc#2061](https://github.com/AlexxIT/go2rtc/issues/2061)) and takes WebRTC down for every camera. So a camera that's on the cloud stream plays over HLS, and that includes local streaming being turned off or paused, and setups where it starts off because go2rtc uses an external server. When a camera falls back to the cloud, or local streaming pauses, its open WebRTC views are closed and the Nanit card reloads its player over HLS. On Home Assistant before 2026.8.3 they aren't closed, so the picture freezes until the card notices, about 8 seconds or more. A camera dialog left open across that may need reopening.
- Reloading the integration ends that wait, so local is tried again on the next view. It also ends the pause after two misses in a row, as the repair's retry button does. Restarting Home Assistant keeps the pause.

## Troubleshooting

| Problem | Solution |
|---------|----------|
| MFA code rejected | Codes expire fast — use the latest one. |
| Stream not playing | Verify HA can reach `rtmps://media-secured.nanit.com`. The Stream integration is pulled in automatically; on installs without `default_config:` an older version left it out, and the picture silently fell back to still images. |
| Local streaming not used | Check **Settings → System → Repairs** for a Nanit repair, which names the address the camera was told to use. Allow TCP 1935 to Home Assistant in the host firewall or your router. In a container or with a second network, you may also need the advertised address. See [Local streaming](#local-streaming). |
| Repair: Nanit local streaming could not start | Home Assistant couldn't listen on the local streaming port, so the cloud stream is used. Pick another port under **Configure → Local streaming**, or turn local streaming off there. |
| Repair: Nanit local streaming keeps failing | The camera reached Home Assistant but the connection kept failing, so local streaming is paused and retried every 24 hours. This is probably a bug: please open an issue with a debug log. The repair can retry local streaming now or turn it off. |
| Local streaming keeps getting declined with nothing else streaming | The camera can get stuck refusing new streams even when nothing else is watching. To confirm, turn on **Enable debug logging** from the integration's menu. A stuck camera answers `403 Forbidden: Number of Mobile App connections above limit` with no other Nanit app or device in use. Unplug it for about 30 seconds and plug it back in. |
| FFmpeg error at startup (Home Assistant Core) | Nanit depends on Home Assistant's FFmpeg integration (for stills from the live stream), which logs an error at startup when no ffmpeg binary is installed, whether or not that option is on. Install FFmpeg and restart Home Assistant. Home Assistant OS and Container include it. |
| Stream frozen or stale | Run the `nanit.reset_stream` action on the camera entity (the dashboard card does this automatically when its stream stays stalled after it reloads its player, but not while the page is hidden or the card is scrolled out of view). |
| Sensors unavailable | WebSocket reconnects automatically. Try reloading the integration if it persists. |
| A camera command (power, night light, sound machine) fails with "The camera isn't connected right now" or "The command couldn't be sent to the camera" | Home Assistant couldn't reach the camera, or got no answer in time, and the control went back to its old state. Try again once the camera is back online. When it only timed out, the camera may still have applied the change, and the control updates when the camera reports it. |
| Temperature or humidity shows unknown (`--` on the card) | The camera isn't reporting a reading. The Nanit app shows dashes for it too. |
| Sound & Light not using the local connection | Check that it's on the same network as HA. For a machine paired with a baby or added by ID, you can also set its IP in the options (see [Local connection](#local-connection)). The Nanit app on the same network can hold the speaker's only local slot. |
| Sound & Light Machine entities unavailable after startup, and the log says it failed to start | It couldn't start within a minute when the integration loaded, for example while Nanit's cloud was slow. It is stopped and isn't tried again on its own. Reload the integration once Nanit is reachable. |
| Re-authentication required | Session expired — click the notification to re-enter credentials. |
| Warning that part of Nanit's list of babies could not be read | An entry in the list couldn't be read when the integration started, so it removed no device that has left your Nanit account. Reload the integration to read the list again. If you've confirmed in the Nanit app that a device is gone, you can also remove it from its Home Assistant device page. |
| Repair: Nanit camera failed to connect | The camera couldn't be reached when the integration started, so its entities weren't set up. Home Assistant checks Nanit every 5 minutes and reloads the integration once by itself when Nanit reports the camera online. If that doesn't bring it back, reload the integration once the camera works in the Nanit app. |
| Motion and Sound, or the WiFi sensors, missing or unavailable since startup | Nanit's cloud couldn't be reached for them when the integration started, so they weren't set up. Reload the integration. |
| Other issues | Check **Settings → System → Logs** (filter for `nanit`) or download diagnostics from the integration page. |

## Known limitations

- Authentication, motion/sound events and camera control always require the Nanit cloud, so there is no fully offline mode. Video stays on your network with [local streaming](#local-streaming).
- Motion and sound detection and the notification event are polled every 30 seconds (up to ~30s delay).
- Without local streaming, live video requires your HA instance to reach `rtmps://media-secured.nanit.com`.

## Removing the integration

1. Go to **Settings → Devices & Services → Nanit**, open the three dot menu on the entry, and choose **Delete**. This removes all Nanit devices and entities and deletes the stored account tokens.
2. If you installed it from the Marketplace, open **Settings → Marketplace → Nanit** and select **Uninstall** in the three dot menu. Restart Home Assistant if a repair asks you to. With HACS (Home Assistant 2026.10 and earlier), use **HACS → Nanit → three dot menu → Remove**, then restart Home Assistant.

Home Assistant keeps a few files after removal: `.storage/nanit_sl_state_*` (the last state of each Sound & Light Machine) and the `.storage/nanit_local_stream/` folder (the local streaming certificate and key). Delete them by hand if you want. The card's dashboard resource stays too: remove `/nanit-card/nanit-card.js` under **Settings → Dashboards → ⋮ → Resources**, or from your resources list in YAML mode. Care log statistics, if the import was on, stay in the recorder until you delete them: restart Home Assistant after removing the integration, then delete them in **Developer tools → Statistics** (see [Care log statistics](#care-log-statistics)).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and PR workflow.

## License

[MIT](LICENSE)

# Nanit activity API: what is known

[Issue #49](https://github.com/wealthystudent/ha-nanit/issues/49) asked for the feeding, diaper and sleep data the Nanit app shows. This page records what shipped and what is still open.

## Shipped: Care Logs

Care Logs come from `GET /babies/{baby_uid}/calendar?start=<unix>&end=<unix>`. Both bounds are required whole seconds: the API answers 422 to a missing or fractional one. The integration reads the diaper changes, bottles, nursing and pumping sessions as sensors and a calendar (#220), and as long-term statistics (#238). See [Care Logs](../README.md#care-logs) and [testing-care-logs.md](testing-care-logs.md).

No Insights plan is needed. Nanit offers Care Logs to Owner and Admin accounts, and answers HTTP 403 to an account whose role can't read them.

## Still open

The integration doesn't use any of these yet. The calendar's sleep rows are already in what it fetches. The other endpoints come from other open source Nanit clients and comments in #49, and nobody has checked them against this integration or whether they need an Insights plan.

- **Sleep entries in the calendar.** `/calendar` already returns `sleep` rows (naps logged in the app), `auto_sleep` rows (the camera's own sleep sessions) and `semi_auto_sleep` rows. The integration skips all three today. Another client reports that `net_duration` can come back doubled, so `duration` is the safer field.
- **Sleep state.** `GET /babies/{baby_uid}/events?limit=N` lists transitions such as `PUT_IN_BED`, `FELL_ASLEEP`, `WOKE_UP` and `REMOVED`. It takes a count, not a time range. `GET /babies/{baby_uid}/events/last` returns only the newest one, so it is a cheap poll. Nanit posts `FELL_ASLEEP` and `WOKE_UP` up to about 17 minutes late, so an "asleep" sensor built on them lags.
- **Sleep stats.** `GET /babies/{baby_uid}/stats/latest` returns the last night or nap: its asleep and awake periods, how often the baby woke, total sleep and awake time, and time out of the crib.
- **Daily summaries.** `GET /babies/{baby_uid}/feed?start=<unix>&end=<unix>` holds the app's daily reports, as rows of `kind: summary`.

New sensors on these should reuse the care log handling of HTTP 403 and 429, so a refused or throttled account isn't asked again every poll.

## Checking an endpoint

`tools/nanit-activities.py` asks a list of guessed endpoints, `/events` among them, and prints what each answers: 200 means it works, 403 that it exists but the account can't read it, 404 that it doesn't exist.

```bash
# From the ha-nanit repo root:
just login              # saves a session in .nanit-session
uv run tools/nanit-activities.py --verbose
```

It needs `uv run`, since plain `python3` lacks its dependencies. It removes signed URLs from what it prints, but the output still holds baby names and ids. Replace them with placeholders such as `{baby_uid}` before you share it in #49.

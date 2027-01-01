"""The actions that add an entry to a baby's Care Logs in Nanit.

Each one names the baby by its care log calendar, and sends one entry with one
request. It ends without an error only when Nanit accepted the entry. Nothing
of an entry, a note least of all, is written to the log or returned.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

import homeassistant.helpers.config_validation as cv
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from aionanit.exceptions import (
    NanitAuthError,
    NanitError,
    NanitRateLimited,
    NanitRequestRefused,
)
from aionanit.models import (
    NewBottleFeed,
    NewCareLog,
    NewDiaperChange,
    NewNursing,
    NewPumping,
)

from .baby_code import care_log_calendar_id
from .const import CARE_LOG_EARLIEST, DOMAIN, is_care_log_source_note, is_read_only
from .coordinator import NanitCareLogCoordinator

if TYPE_CHECKING:
    # See config_flow.py.
    import probatio as vol

    from . import NanitConfigEntry
else:
    import voluptuous as vol

_LOGGER = logging.getLogger(__name__)

ATTR_AMOUNT = "amount"
ATTR_CALENDAR = "calendar"
ATTR_KIND = "kind"
ATTR_LEFT_AMOUNT = "left_amount"
ATTR_LEFT_MINUTES = "left_minutes"
ATTR_MINUTES = "minutes"
ATTR_NOTE = "note"
ATTR_RIGHT_AMOUNT = "right_amount"
ATTR_RIGHT_MINUTES = "right_minutes"
ATTR_START = "start"
ATTR_TIME = "time"
ATTR_UNIT = "unit"

DIAPER_KINDS = ("pee", "poo", "mixed", "dry")
UNITS = {"ml": UnitOfVolume.MILLILITERS, "fl_oz": UnitOfVolume.FLUID_OUNCES}

# What one entry may hold: far above a real one, low enough to catch a slip
# such as an amount in mL given as fl oz.
MAX_AMOUNT_ML = 1000
MAX_MINUTES = 180
# The most characters of a note the calendar shows.
MAX_NOTE_LENGTH = 500

# Added to the note when the option is on. Not translated: it is kept in
# Nanit, where everyone on the account sees it, whatever their language.
SOURCE_NOTE = "Added from Home Assistant"


def _number(value: Any) -> float:
    """Return a number, which may be given as text. True and False don't count."""
    if not isinstance(value, bool):
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            pass
    raise vol.Invalid("expected a number")


_MINUTES = vol.All(_number, vol.Range(min=0, max=MAX_MINUTES))


def _schema(fields: dict[vol.Marker, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(ATTR_CALENDAR): cv.entity_domain("calendar"),
            **fields,
            vol.Optional(ATTR_NOTE, default=""): cv.string,
        }
    )


def _invalid(key: str, **placeholders: str) -> ServiceValidationError:
    """Return the error for a call that can't work as given. Nothing was sent."""
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


def _failed(key: str, **placeholders: str) -> HomeAssistantError:
    """Return the error for an entry that wasn't added, or may not have been."""
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


# ---------------------------------------------------------------------------
# From what was typed to an entry
# ---------------------------------------------------------------------------


def _milliliters(amount: float, unit: str) -> float:
    """Return an amount in mL, to the hundredth Nanit keeps."""
    milliliters = VolumeConverter.convert(amount, UNITS[unit], UnitOfVolume.MILLILITERS)
    if not 0 <= milliliters <= MAX_AMOUNT_ML:  # also when it is not a number at all
        raise _invalid("care_log_add_amount")
    return round(milliliters, 2)


def _seconds(minutes: float) -> int:
    return round(minutes * 60)


def _time(given: datetime | None, now: datetime, length: int = 0) -> int:
    """Return when an entry of ``length`` seconds starts, in whole Unix seconds.

    Without a time given, it ends now. A time without an offset is on Home
    Assistant's clock; in the hour that repeats when the clocks go back it
    means the first one. Seconds are cut, not rounded, so that now never
    becomes the future.
    """
    if given is None:
        return int(now.timestamp()) - length
    try:
        local = given if given.tzinfo else given.replace(tzinfo=dt_util.get_default_time_zone())
        moment = dt_util.as_utc(local)
        # The clocks skip an hour when they go forward: no such time.
        skipped = moment.astimezone(local.tzinfo).replace(tzinfo=None) != local.replace(tzinfo=None)
    except OverflowError:
        raise _invalid("care_log_add_time") from None
    if not CARE_LOG_EARLIEST <= moment <= now:
        raise _invalid("care_log_add_time")
    if skipped:
        raise _invalid("care_log_add_time_skipped")
    if moment + timedelta(seconds=length) > now:
        raise _invalid("care_log_add_not_ended")
    return int(moment.timestamp())


def _diaper_change(data: dict[str, Any], now: datetime, comment: str) -> NewCareLog:
    return NewDiaperChange(
        time=_time(data.get(ATTR_TIME), now), comment=comment, change_type=data[ATTR_KIND]
    )


def _bottle_feed(data: dict[str, Any], now: datetime, comment: str) -> NewCareLog:
    amount = _milliliters(data[ATTR_AMOUNT], data[ATTR_UNIT])
    if not amount:
        raise _invalid("care_log_add_amount")
    return NewBottleFeed(time=_time(data.get(ATTR_TIME), now), comment=comment, amount_ml=amount)


def _nursing(data: dict[str, Any], now: datetime, comment: str) -> NewCareLog:
    left, right = _seconds(data[ATTR_LEFT_MINUTES]), _seconds(data[ATTR_RIGHT_MINUTES])
    if not left + right:
        raise _invalid("care_log_add_no_minutes")
    return NewNursing(
        time=_time(data.get(ATTR_START), now, left + right),
        comment=comment,
        left_duration_s=left,
        right_duration_s=right,
    )


def _pumping(data: dict[str, Any], now: datetime, comment: str) -> NewCareLog:
    left = _milliliters(data[ATTR_LEFT_AMOUNT], data[ATTR_UNIT])
    right = _milliliters(data[ATTR_RIGHT_AMOUNT], data[ATTR_UNIT])
    if not left + right:
        raise _invalid("care_log_add_amount")
    length = _seconds(data[ATTR_MINUTES])
    return NewPumping(
        time=_time(data.get(ATTR_START), now, length),
        comment=comment,
        left_amount_ml=left,
        right_amount_ml=right,
        duration_s=length,
    )


type _Build = Callable[[dict[str, Any], datetime, str], NewCareLog]

ACTIONS: dict[str, tuple[_Build, vol.Schema]] = {
    "add_diaper_change": (
        _diaper_change,
        _schema(
            {
                vol.Required(ATTR_KIND): vol.In(DIAPER_KINDS),
                vol.Optional(ATTR_TIME): cv.datetime,
            }
        ),
    ),
    "add_bottle_feed": (
        _bottle_feed,
        _schema(
            {
                vol.Required(ATTR_AMOUNT): _number,
                vol.Required(ATTR_UNIT): vol.In(UNITS),
                vol.Optional(ATTR_TIME): cv.datetime,
            }
        ),
    ),
    "add_nursing": (
        _nursing,
        _schema(
            {
                vol.Optional(ATTR_LEFT_MINUTES, default=0): _MINUTES,
                vol.Optional(ATTR_RIGHT_MINUTES, default=0): _MINUTES,
                vol.Optional(ATTR_START): cv.datetime,
            }
        ),
    ),
    "add_pumping": (
        _pumping,
        _schema(
            {
                vol.Optional(ATTR_LEFT_AMOUNT, default=0): _number,
                vol.Optional(ATTR_RIGHT_AMOUNT, default=0): _number,
                vol.Required(ATTR_UNIT): vol.In(UNITS),
                vol.Required(ATTR_MINUTES): _MINUTES,
                vol.Optional(ATTR_START): cv.datetime,
            }
        ),
    ),
}


# ---------------------------------------------------------------------------
# Sending it
# ---------------------------------------------------------------------------


async def _async_check_permission(call: ServiceCall, calendar: str) -> None:
    """Refuse a caller who may not control the calendar, as an entity action does."""
    if call.context.user_id is None:
        return
    user = await call.hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context, entity_id=calendar, permission=POLICY_CONTROL)
    if not user.is_active:
        raise Unauthorized(context=call.context, entity_id=calendar, permission=POLICY_CONTROL)
    if not user.permissions.check_entity(calendar, POLICY_CONTROL):
        raise Unauthorized(context=call.context, entity_id=calendar, permission=POLICY_CONTROL)


@callback
def _writable_reader(hass: HomeAssistant, calendar: str) -> NanitCareLogCoordinator:
    """Return the reader behind a care log calendar, if an entry may be sent for it now."""
    registered = er.async_get(hass).async_get(calendar)
    if registered is None or registered.platform != DOMAIN or not registered.config_entry_id:
        raise _invalid("care_log_add_not_a_calendar", calendar=calendar)
    if registered.disabled:
        raise _invalid("care_log_add_calendar_disabled", calendar=calendar)
    entry: NanitConfigEntry | None = hass.config_entries.async_get_entry(registered.config_entry_id)
    # An entry stays loaded while Home Assistant stops.
    if entry is None or entry.state is not ConfigEntryState.LOADED or hass.is_stopping:
        raise _failed("care_log_add_not_loaded", calendar=calendar)
    if is_read_only(entry):
        raise _invalid("care_log_add_read_only")
    for baby_uid, coordinator in entry.runtime_data.hub.care_log_coordinators.items():
        if care_log_calendar_id(entry.entry_id, baby_uid) == registered.unique_id:
            if coordinator.throttled:
                raise _failed("care_log_add_held")
            return coordinator
    raise _failed("care_log_add_not_loaded", calendar=calendar)


def _mark_seen(renewal: asyncio.Task[str]) -> None:
    """Mark a renewal's failure as seen: the action may have been given up by then.

    Python would log it otherwise, with what Nanit said.
    """
    if not renewal.cancelled():
        renewal.exception()


async def _async_add(build: _Build, call: ServiceCall) -> None:
    """Check a call, then send its entry with one request."""
    hass, calendar = call.hass, call.data[ATTR_CALENDAR]
    await _async_check_permission(call, calendar)
    coordinator = _writable_reader(hass, calendar)
    entry = coordinator.config_entry
    comment = call.data[ATTR_NOTE].strip()
    if is_care_log_source_note(entry):
        comment = f"{comment} · {SOURCE_NOTE}" if comment else SOURCE_NOTE
    if len(comment) > MAX_NOTE_LENGTH:
        raise _invalid("care_log_add_note", limit=str(MAX_NOTE_LENGTH))
    new = build(call.data, dt_util.utcnow(), comment)

    # Errors are raised outside the handlers, so that nothing of the
    # library's is chained to them.
    failure: HomeAssistantError | None = None
    token = ""
    # In a task of its own: giving up on the action must not stop a renewal
    # halfway, which could lose the new sign-in.
    renewal = hass.async_create_task(entry.runtime_data.hub.client.async_get_access_token())
    renewal.add_done_callback(_mark_seen)
    await asyncio.wait([renewal])
    try:
        token = renewal.result()
    except NanitError as err:
        _LOGGER.debug("Care log entry not sent: no access token (%s)", type(err).__name__)
        failure = _failed("care_log_add_sign_in")
    if failure is not None:
        raise failure

    # Renewing the token can take a while: check again, just before sending.
    await _async_check_permission(call, calendar)
    if _writable_reader(hass, calendar) is not coordinator:
        raise _failed("care_log_add_not_loaded", calendar=calendar)
    try:
        await coordinator.async_add_entry(token, new)
    except NanitRateLimited:
        failure = _failed("care_log_add_throttled")
    except NanitRequestRefused as err:
        failure = _failed("care_log_add_refused", status=str(err.status))
    except NanitAuthError:
        failure = _failed("care_log_add_sign_in")
    except NanitError as err:
        _LOGGER.debug("Care log entry sent, no clear answer (%s)", type(err).__name__)
        failure = _failed("care_log_add_unclear")
    if failure is not None:
        raise failure


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions, once for every Nanit sign-in."""
    for name, (build, schema) in ACTIONS.items():
        hass.services.async_register(DOMAIN, name, partial(_async_add, build), schema=schema)

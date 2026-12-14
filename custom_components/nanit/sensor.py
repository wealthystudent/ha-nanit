"""Sensor entities for Nanit."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    LIGHT_LUX,
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfFrequency,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from aionanit.models import CameraState, CareLog, NetworkInfo

from . import NanitConfigEntry
from .aionanit_sl.models import SoundLightFullState
from .baby_code import baby_code, baby_display_name
from .coordinator import (
    CARE_LOG_BOTTLE,
    CARE_LOG_DIAPER,
    CARE_LOG_NURSING,
    CARE_LOG_PUMPING,
    CareLogData,
    NanitActivityCoordinator,
    NanitCareLogCoordinator,
    NanitNetworkCoordinator,
    NanitPushCoordinator,
    NanitSoundLightCoordinator,
)
from .entity import (
    NanitActivityEntity,
    NanitCareLogEntity,
    NanitEntity,
    NanitNetworkEntity,
    NanitSoundLightEntity,
)
from .sleep_state import SLEEP_STATES, SleepBlock, SleepDay

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class NanitSensorEntityDescription(SensorEntityDescription):
    """Description for Nanit sensor."""

    value_fn: Callable[[CameraState], float | int | None]


@dataclass(frozen=True, kw_only=True)
class NanitSLSensorEntityDescription(SensorEntityDescription):
    """Description for Nanit Sound & Light sensor."""

    value_fn: Callable[[SoundLightFullState], str | float | int | None]


SENSORS: tuple[NanitSensorEntityDescription, ...] = (
    NanitSensorEntityDescription(
        key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=True,
        value_fn=lambda state: state.sensors.temperature,
    ),
    NanitSensorEntityDescription(
        key="humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=True,
        suggested_display_precision=1,
        value_fn=lambda state: state.sensors.humidity,
    ),
    NanitSensorEntityDescription(
        key="light",
        device_class=SensorDeviceClass.ILLUMINANCE,
        native_unit_of_measurement=LIGHT_LUX,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.sensors.light,
    ),
)

SL_SENSORS: tuple[NanitSLSensorEntityDescription, ...] = (
    NanitSLSensorEntityDescription(
        key="sl_temperature",
        translation_key="sl_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=True,
        suggested_display_precision=1,
        value_fn=lambda state: (
            round(state.temperature_c, 2) if state.temperature_c is not None else None
        ),
    ),
    NanitSLSensorEntityDescription(
        key="sl_humidity",
        translation_key="sl_humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=True,
        suggested_display_precision=1,
        value_fn=lambda state: (
            round(state.humidity_pct, 2) if state.humidity_pct is not None else None
        ),
    ),
    NanitSLSensorEntityDescription(
        key="sl_battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        # The device reports a coarse 5-bucket state of charge, mapped to
        # representative percentages by the transport.
        value_fn=lambda state: state.battery_percent,
    ),
    NanitSLSensorEntityDescription(
        key="sl_firmware",
        translation_key="sl_firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.firmware_version,
    ),
)


@dataclass(frozen=True, kw_only=True)
class NanitNetworkSensorDescription(SensorEntityDescription):
    """Description for network diagnostic sensors."""

    value_fn: Callable[[NetworkInfo], str | int | None]


NETWORK_SENSORS: tuple[NanitNetworkSensorDescription, ...] = (
    NanitNetworkSensorDescription(
        key="wifi_ssid",
        translation_key="wifi_ssid",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda net: net.ssid,
    ),
    NanitNetworkSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda net: net.signal_dbm,
    ),
    NanitNetworkSensorDescription(
        key="wifi_frequency",
        translation_key="wifi_frequency",
        device_class=SensorDeviceClass.FREQUENCY,
        native_unit_of_measurement=UnitOfFrequency.MEGAHERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda net: net.frequency_mhz,
    ),
)


type CareLogAttributes = dict[str, str | float | int | None]

# Diaper change types the Nanit app offers, counted separately in attributes.
DIAPER_CHANGE_TYPES = ("pee", "poo", "mixed", "dry")


def _has_care_logs(data: CareLogData) -> bool:
    return bool(data.latest)


def _has_sleep(data: CareLogData) -> bool:
    return bool(data.sleep_records)


@dataclass(frozen=True, kw_only=True)
class NanitCareLogSensorDescription(SensorEntityDescription):
    """Description for Care Log sensors.

    ``in_use_fn`` says whether a first fetch shows the account uses what
    the sensor reports, which decides whether it is enabled by default.
    """

    value_fn: Callable[[CareLogData], datetime | float | int | None]
    attrs_fn: Callable[[CareLogData], CareLogAttributes] | None = None
    in_use_fn: Callable[[CareLogData], bool] = _has_care_logs


def _time(log: CareLog | None) -> datetime | None:
    return dt_util.utc_from_timestamp(log.timestamp) if log is not None else None


def _moment(timestamp: float | None) -> datetime | None:
    return dt_util.utc_from_timestamp(timestamp) if timestamp is not None else None


def _minutes(seconds: float | None) -> float | None:
    return round(seconds / 60, 1) if seconds is not None else None


def _rounded(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


def _pumped_ml(log: CareLog) -> float | None:
    amounts = [a for a in (log.left_amount_ml, log.right_amount_ml) if a is not None]
    return sum(amounts) if amounts else None


def _nursing_s(log: CareLog) -> float:
    return (log.left_duration_s or 0.0) + (log.right_duration_s or 0.0)


def _today(data: CareLogData, *log_types: str) -> list[CareLog]:
    return [log for log in data.today if log.log_type in log_types]


def _last_feeding(data: CareLogData) -> CareLog | None:
    feeds = [log for t in (CARE_LOG_BOTTLE, CARE_LOG_NURSING) if (log := data.latest.get(t))]
    return max(feeds, key=lambda log: log.timestamp, default=None)


def _last_diaper_attrs(data: CareLogData) -> CareLogAttributes:
    log = data.latest.get(CARE_LOG_DIAPER)
    if log is None:
        return {}
    # Only the types the app offers: the value is API text shown to users.
    kind = log.change_type if log.change_type in DIAPER_CHANGE_TYPES else None
    return {"change_type": kind}


def _last_feeding_attrs(data: CareLogData) -> CareLogAttributes:
    log = _last_feeding(data)
    if log is None:
        return {}
    if log.log_type == CARE_LOG_BOTTLE:
        return {"feeding_type": "bottle", "amount_ml": _rounded(log.feed_amount_ml)}
    return {
        "feeding_type": "nursing",
        "left_minutes": _minutes(log.left_duration_s),
        "right_minutes": _minutes(log.right_duration_s),
    }


def _last_pumping_attrs(data: CareLogData) -> CareLogAttributes:
    log = data.latest.get(CARE_LOG_PUMPING)
    if log is None:
        return {}
    return {"amount_ml": _rounded(_pumped_ml(log)), "duration_minutes": _minutes(log.duration_s)}


def _diapers_today_attrs(data: CareLogData) -> CareLogAttributes:
    diapers = _today(data, CARE_LOG_DIAPER)
    return {kind: sum(log.change_type == kind for log in diapers) for kind in DIAPER_CHANGE_TYPES}


def _feedings_today_attrs(data: CareLogData) -> CareLogAttributes:
    return {
        "bottle": len(_today(data, CARE_LOG_BOTTLE)),
        "nursing": len(_today(data, CARE_LOG_NURSING)),
    }


CARE_LOG_SENSORS: tuple[NanitCareLogSensorDescription, ...] = (
    NanitCareLogSensorDescription(
        key="last_diaper_change",
        translation_key="last_diaper_change",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: _time(data.latest.get(CARE_LOG_DIAPER)),
        attrs_fn=_last_diaper_attrs,
    ),
    NanitCareLogSensorDescription(
        key="last_feeding",
        translation_key="last_feeding",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: _time(_last_feeding(data)),
        attrs_fn=_last_feeding_attrs,
    ),
    NanitCareLogSensorDescription(
        key="last_pumping",
        translation_key="last_pumping",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: _time(data.latest.get(CARE_LOG_PUMPING)),
        attrs_fn=_last_pumping_attrs,
    ),
    NanitCareLogSensorDescription(
        key="diaper_changes_today",
        translation_key="diaper_changes_today",
        value_fn=lambda data: len(_today(data, CARE_LOG_DIAPER)),
        attrs_fn=_diapers_today_attrs,
    ),
    NanitCareLogSensorDescription(
        key="feedings_today",
        translation_key="feedings_today",
        value_fn=lambda data: len(_today(data, CARE_LOG_BOTTLE, CARE_LOG_NURSING)),
        attrs_fn=_feedings_today_attrs,
    ),
    NanitCareLogSensorDescription(
        key="bottle_volume_today",
        translation_key="bottle_volume_today",
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.MILLILITERS,
        suggested_display_precision=0,
        value_fn=lambda data: round(
            sum(log.feed_amount_ml or 0.0 for log in _today(data, CARE_LOG_BOTTLE)), 1
        ),
    ),
    NanitCareLogSensorDescription(
        key="nursing_time_today",
        translation_key="nursing_time_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=lambda data: round(
            sum(_nursing_s(log) for log in _today(data, CARE_LOG_NURSING)) / 60, 1
        ),
    ),
    NanitCareLogSensorDescription(
        key="pumped_volume_today",
        translation_key="pumped_volume_today",
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.MILLILITERS,
        suggested_display_precision=0,
        value_fn=lambda data: round(
            sum(_pumped_ml(log) or 0.0 for log in _today(data, CARE_LOG_PUMPING)), 1
        ),
    ),
    # Sleep, from the camera's sessions and the naps logged by hand (see
    # care_log_sleep). The start, the end and the length are those of one
    # sleep, the most recent finished one. The last length is in minutes,
    # as most of a day's sleeps are naps; the day's total is in hours. Both
    # are durations, so a user can show them in another unit.
    NanitCareLogSensorDescription(
        key="last_sleep_start",
        translation_key="last_sleep_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: _moment(data.sleep.last_sleep_start),
        in_use_fn=_has_sleep,
    ),
    NanitCareLogSensorDescription(
        key="last_sleep_end",
        translation_key="last_sleep_end",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: _moment(data.sleep.last_sleep_end),
        in_use_fn=_has_sleep,
    ),
    NanitCareLogSensorDescription(
        key="last_sleep_length",
        translation_key="last_sleep_length",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=lambda data: _minutes(data.sleep.last_sleep_length),
        in_use_fn=_has_sleep,
    ),
    NanitCareLogSensorDescription(
        key="sleep_today",
        translation_key="sleep_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=1,
        value_fn=lambda data: round(data.sleep.sleep_today / 3600, 2),
        in_use_fn=_has_sleep,
    ),
    NanitCareLogSensorDescription(
        key="sleep_sessions_today",
        translation_key="sleep_sessions_today",
        value_fn=lambda data: data.sleep.sleep_sessions_today,
        in_use_fn=_has_sleep,
    ),
)


type SleepAttributes = dict[str, str | int | list[dict[str, str | int | None]] | None]


@dataclass(frozen=True, kw_only=True)
class NanitSleepDaySensorDescription(SensorEntityDescription):
    """Description for the sleep summary sensors (wake window, naps, night)."""

    value_fn: Callable[[SleepDay], datetime | int | None]
    attrs_fn: Callable[[SleepDay], SleepAttributes] | None = None


def _whole_minutes(span: timedelta) -> int:
    return round(span.total_seconds() / 60)


def _iso(at: datetime | None) -> str | None:
    return at.isoformat() if at is not None else None


def _night_minutes(day: SleepDay) -> int | None:
    return _whole_minutes(day.last_night.asleep) if day.last_night is not None else None


def _night_attrs(day: SleepDay) -> SleepAttributes:
    night = day.last_night
    if night is None:
        return {}
    return {"bedtime": _iso(night.start), "woke_up": _iso(night.end), "wakings": night.wakings}


def _nap(nap: SleepBlock) -> dict[str, str | int | None]:
    # A nap still going has no minutes yet, as in Nap sleep today.
    minutes = _whole_minutes(nap.asleep) if nap.end is not None else None
    return {"start": _iso(nap.start), "end": _iso(nap.end), "minutes": minutes}


SLEEP_DAY_SENSORS: tuple[NanitSleepDaySensorDescription, ...] = (
    NanitSleepDaySensorDescription(
        key="wake_window_start",
        translation_key="wake_window_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda day: day.last_woke,
    ),
    NanitSleepDaySensorDescription(
        key="woke_for_the_day",
        translation_key="woke_for_the_day",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda day: day.woke_for_day,
    ),
    NanitSleepDaySensorDescription(
        key="bedtime",
        translation_key="bedtime",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda day: day.bedtime,
    ),
    NanitSleepDaySensorDescription(
        key="night_sleep",
        translation_key="night_sleep",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=_night_minutes,
        attrs_fn=_night_attrs,
    ),
    NanitSleepDaySensorDescription(
        key="naps_today",
        translation_key="naps_today",
        value_fn=lambda day: len(day.naps),
        attrs_fn=lambda day: {"naps": [_nap(nap) for nap in day.naps]},
    ),
    NanitSleepDaySensorDescription(
        key="nap_sleep_today",
        translation_key="nap_sleep_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=lambda day: _whole_minutes(day.nap_sleep),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NanitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Nanit sensors for all devices on the account."""
    entities: list[SensorEntity] = []
    for cam_data in entry.runtime_data.cameras.values():
        for description in SENSORS:
            entities.append(NanitSensor(cam_data.push_coordinator, description))

        # Network diagnostic sensors (optional)
        net_coordinator = cam_data.network_coordinator
        if net_coordinator is not None:
            for net_description in NETWORK_SENSORS:
                entities.append(NanitNetworkSensor(net_coordinator, net_description))

        # Sleep state from the activity timeline (optional)
        activity_coordinator = cam_data.activity_coordinator
        if activity_coordinator is not None:
            entities.append(NanitSleepStateSensor(activity_coordinator))
            entities.append(NanitSleepStateSinceSensor(activity_coordinator))
            for sleep_description in SLEEP_DAY_SENSORS:
                entities.append(NanitSleepDaySensor(activity_coordinator, sleep_description))

    # Care Log sensors: one set per baby care log reader, like the calendar.
    # On the camera's device only when that camera was set up; a baby
    # without one, or whose camera failed, gets sensors of their own.
    cameras = entry.runtime_data.cameras
    for care_coordinator in entry.runtime_data.hub.care_log_coordinators.values():
        camera_uid = care_coordinator.baby.camera_uid
        for care_description in CARE_LOG_SENSORS:
            entities.append(
                NanitCareLogSensor(
                    care_coordinator,
                    care_description,
                    entry_id=entry.entry_id,
                    camera_uid=camera_uid if camera_uid and camera_uid in cameras else None,
                )
            )

    # Sound & Light Machine sensors
    for speaker_data in entry.runtime_data.speakers.values():
        for sl_description in SL_SENSORS:
            entities.append(NanitSLSensor(speaker_data.coordinator, sl_description))
        entities.append(NanitSLConnectionModeSensor(speaker_data.coordinator))
        entities.append(NanitSLWifiSensor(speaker_data.coordinator))

    async_add_entities(entities)


class NanitSensor(NanitEntity, SensorEntity):
    """Nanit Sensor."""

    entity_description: NanitSensorEntityDescription

    def __init__(
        self,
        coordinator: NanitPushCoordinator,
        description: NanitSensorEntityDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.camera.uid}_{description.key}"

    @property
    def native_value(self) -> float | int | None:
        """Return the state of the sensor."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)


class NanitSleepStateSensor(NanitActivityEntity, SensorEntity):
    """The baby's sleep state as the Nanit app's activity timeline shows it.

    Follows the timeline, so it changes when Nanit records the event: some
    minutes after the baby falls asleep or wakes up, not at that moment.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_translation_key = "sleep_state"

    def __init__(self, coordinator: NanitActivityCoordinator) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_options = list(SLEEP_STATES)
        self._attr_unique_id = f"{coordinator.baby.camera_uid}_sleep_state"

    @property
    def native_value(self) -> str | None:
        """Return the sleep state, or None until one is known."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.state

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Return the Nanit event that started the state, and its own time."""
        event = self.coordinator.data.event if self.coordinator.data is not None else None
        if event is None:
            return None
        return {
            "event": event.detail_key.lower(),
            "event_time": dt_util.as_local(dt_util.utc_from_timestamp(event.timestamp)).isoformat(),
        }


class NanitSleepStateSinceSensor(NanitActivityEntity, SensorEntity):
    """When the current sleep state started, by the timeline event's own time."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "sleep_state_since"

    def __init__(self, coordinator: NanitActivityCoordinator) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.baby.camera_uid}_sleep_state_since"

    @property
    def native_value(self) -> datetime | None:
        """Return when the current state started, or None until one is known."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.since


class NanitSleepDaySensor(NanitActivityEntity, SensorEntity):
    """Today's sleep summary: wake window, woke for the day, bedtime, night and naps.

    Worked out from the timeline's own event times, so it is as exact as the
    Nanit app, and as late as the timeline (about 15 minutes).
    """

    entity_description: NanitSleepDaySensorDescription
    # The nap list changes as naps end; history needs only the count.
    _unrecorded_attributes = frozenset({"naps"})

    def __init__(
        self,
        coordinator: NanitActivityCoordinator,
        description: NanitSleepDaySensorDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.baby.camera_uid}_{description.key}"

    @property
    def _day(self) -> SleepDay | None:
        """Return today's summary, or None while there is none to show.

        While the plan has no sleep tracking the coordinator keeps no log, so
        an empty day would read as no naps and no nap sleep, which is a
        claim about the baby rather than an unknown.
        """
        data = self.coordinator.data
        if data is None or self.coordinator.sleep_tracking_off:
            return None
        return data.day

    @property
    def native_value(self) -> datetime | int | None:
        """Return the sensor value, or None until the timeline gives one."""
        day = self._day
        return self.entity_description.value_fn(day) if day is not None else None

    @property
    def extra_state_attributes(self) -> SleepAttributes | None:
        """Return the details behind the value."""
        attrs_fn = self.entity_description.attrs_fn
        day = self._day
        if attrs_fn is None or day is None:
            return None
        return attrs_fn(day)


class NanitSLSensor(NanitSoundLightEntity, SensorEntity):
    """Nanit Sound & Light Machine Sensor (temperature, humidity)."""

    entity_description: NanitSLSensorEntityDescription

    def __init__(
        self,
        coordinator: NanitSoundLightCoordinator,
        description: NanitSLSensorEntityDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.sound_light.speaker_uid}_{description.key}"

    @property
    def native_value(self) -> str | float | int | None:
        """Return the state of the sensor."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)


class NanitSLWifiSensor(NanitSoundLightEntity, SensorEntity):
    """WiFi signal-strength sensor for the S&L, SSID/BSSID/channel as attrs.

    Diagnostic and registry-disabled by default, matching the pattern from
    nanit-sound-light: RSSI updates every poll cycle, so keeping it off by
    default avoids recorder churn for users who don't care.
    """

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "sl_wifi_signal"

    def __init__(
        self,
        coordinator: NanitSoundLightCoordinator,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.sound_light.speaker_uid}_sl_wifi_signal"

    @property
    def native_value(self) -> int | None:
        """Return the WiFi RSSI in dBm."""
        if self.coordinator.data is None:
            return None
        result: int | None = self.coordinator.data.wifi_rssi
        return result

    @property
    def extra_state_attributes(self) -> dict[str, str | int | None]:
        """Return SSID / BSSID / channel as attributes."""
        state = self.coordinator.data
        if state is None:
            return {}
        return {
            "ssid": state.wifi_ssid,
            "bssid": state.wifi_bssid,
            "channel": state.wifi_channel,
        }


class NanitSLConnectionModeSensor(NanitSoundLightEntity, SensorEntity):
    """Diagnostic sensor showing S&L connection type: local, cloud, or unavailable."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "sl_connection_mode"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["local", "cloud", "unavailable"]  # noqa: RUF012

    def __init__(
        self,
        coordinator: NanitSoundLightCoordinator,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.sound_light.speaker_uid}_sl_connection_mode"

    @property
    def available(self) -> bool:
        """Always available so it can report the unavailable connection state."""
        return self.coordinator.last_update_success and self.coordinator.data is not None

    @property
    def native_value(self) -> str:
        """Return the current connection mode."""
        result: str = self.coordinator.sound_light.connection_mode
        return result


class NanitNetworkSensor(NanitNetworkEntity, SensorEntity):
    """Diagnostic sensor for camera WiFi network information."""

    entity_description: NanitNetworkSensorDescription

    def __init__(
        self,
        coordinator: NanitNetworkCoordinator,
        description: NanitNetworkSensorDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.baby.camera_uid}_{description.key}"

    @property
    def native_value(self) -> str | int | None:
        """Return the sensor value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)


class NanitCareLogSensor(NanitCareLogEntity, SensorEntity):
    """Sensor summarising the Care Logs parents keep in the Nanit app."""

    entity_description: NanitCareLogSensorDescription

    def __init__(
        self,
        coordinator: NanitCareLogCoordinator,
        description: NanitCareLogSensorDescription,
        *,
        entry_id: str,
        camera_uid: str | None,
    ) -> None:
        """Initialize for the reader's baby, on its camera's device if camera_uid."""
        super().__init__(coordinator, camera_uid=camera_uid)
        self.entity_description = description
        baby = coordinator.baby
        # Per config entry and baby, like the calendar: a camera moved to
        # another baby can't carry this baby's history over, and two sign-ins
        # that see the same baby each get their own set. The baby is named
        # by its code, so the raw uid never reaches the entity registry.
        self._attr_unique_id = f"{entry_id}_{baby_code(baby.uid)}_{description.key}"
        if not camera_uid:
            # No device to carry the baby's name, so the entity name does.
            self._attr_translation_key = f"{description.key}_baby"
            self._attr_translation_placeholders = {
                "baby_name": baby_display_name(baby.name, baby.uid)
            }
        # Not every family uses Care Logs, or has sleep the camera may show.
        # An account whose first fetch found nothing this sensor reports (no
        # care entry, or no usable sleep record, in its lookback) gets it
        # registered disabled, so it isn't handed a sensor that never
        # changes. No data at all means the first fetch failed, which says
        # nothing about the account, so it is registered enabled and stays
        # unavailable until a fetch succeeds. This is only the default for a
        # new registry entry: one already registered keeps whatever it was
        # set to.
        data = coordinator.data
        self._attr_entity_registry_enabled_default = data is None or description.in_use_fn(data)

    @property
    def native_value(self) -> datetime | float | int | None:
        """Return the sensor value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> CareLogAttributes | None:
        """Return details of the entry or the day's breakdown."""
        attrs_fn = self.entity_description.attrs_fn
        if attrs_fn is None or self.coordinator.data is None:
            return None
        return attrs_fn(self.coordinator.data)

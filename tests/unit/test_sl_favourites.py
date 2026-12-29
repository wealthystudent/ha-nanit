"""Favourites: protobuf contract, state parsing, and the favourite select."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.nanit import select as select_platform
from custom_components.nanit.aionanit_sl import sound_light_pb2 as pb2
from custom_components.nanit.aionanit_sl.exceptions import NanitTransportError
from custom_components.nanit.aionanit_sl.models import (
    SoundLightEventKind,
    SoundLightFavorite,
    SoundLightFullState,
)
from custom_components.nanit.aionanit_sl.sound_light import NanitSoundLight
from custom_components.nanit.aionanit_sl.transport import _MAX_FAVORITES, SoundLightTransport
from custom_components.nanit.select import (
    NanitFavoriteSelect,
    NanitSoundSelect,
    favorite_option_labels,
)

UID = "SPK123"


def make_transport() -> SoundLightTransport:
    return SoundLightTransport(
        access_token_provider=AsyncMock(return_value="test-token"),
        device_token_fetcher=AsyncMock(return_value="dev-token"),
    )


@pytest.fixture
def api() -> SoundLightTransport:
    return make_transport()


def _favorite(favorite_id: int, name: str, **kwargs) -> pb2.Favorite:
    favorite = pb2.Favorite()
    favorite.id.id = favorite_id
    favorite.name = name
    if "track" in kwargs:
        favorite.sound.track = kwargs["track"]
    if "volume" in kwargs:
        favorite.volume = kwargs["volume"]
    if "brightness" in kwargs:
        favorite.brightness = kwargs["brightness"]
    return favorite


def _settings_with_favorites(*favorites: pb2.Favorite, current: int | None = None) -> pb2.Settings:
    settings = pb2.Settings()
    for favorite in favorites:
        settings.favorites.favorites.append(favorite)
    if current is not None:
        settings.currentFavorite.id = current
    return settings


def test_favourite_field_numbers_match_sound_light_app() -> None:
    settings = pb2.Settings.DESCRIPTOR.fields_by_name
    assert settings["favorites"].number == 9
    assert settings["currentFavorite"].number == 10
    get_settings = pb2.GetSettings.DESCRIPTOR.fields_by_name
    assert get_settings["favorites"].number == 10
    assert get_settings["currentFavorite"].number == 11
    favorite = pb2.Favorite.DESCRIPTOR.fields_by_name
    assert {
        name: favorite[name].number
        for name in ("id", "name", "color", "brightness", "sound", "volume")
    } == {
        "id": 1,
        "name": 2,
        "color": 3,
        "brightness": 4,
        "sound": 5,
        "volume": 6,
    }
    assert pb2.FavoriteId.DESCRIPTOR.fields_by_name["id"].number == 1
    assert pb2.FavoritesList.DESCRIPTOR.fields_by_name["favorites"].number == 1


def test_activating_a_favourite_writes_current_favorite_id(api: SoundLightTransport) -> None:
    raw, _ = api.build_control_message(current_favorite_id=4)
    settings = pb2.Message.FromString(raw).request.settings
    assert settings.HasField("currentFavorite")
    assert settings.currentFavorite.id == 4
    # Nothing else is written, so the machine applies the favourite itself.
    assert not settings.HasField("sound")
    assert not settings.HasField("brightness")
    assert not settings.HasField("volume")
    assert not settings.HasField("isOn")


async def test_response_favourites_parse_into_device_state(api: SoundLightTransport) -> None:
    settings = _settings_with_favorites(
        _favorite(1, "Night time", track="White Noise", volume=0.4, brightness=0.2),
        _favorite(2, "Nap"),
        current=1,
    )
    message = pb2.Message(response=pb2.Response(requestId=7, settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())

    state = api.get_device_state(UID)
    assert [item["name"] for item in state["favorites"]] == ["Night time", "Nap"]
    assert state["favorites"][0]["id"] == 1
    assert state["favorites"][0]["sound_name"] == "White Noise"
    assert state["favorites"][0]["volume"] == pytest.approx(0.4)
    assert state["favorites"][0]["brightness"] == pytest.approx(0.2)
    assert state["current_favorite_id"] == 1


async def test_app_push_updates_favourites(api: SoundLightTransport) -> None:
    settings = _settings_with_favorites(_favorite(5, "Bedtime"), current=5)
    message = pb2.Message(request=pb2.Request(id=1, settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())
    state = api.get_device_state(UID)
    assert state["favorites"] == [{"id": 5, "name": "Bedtime"}]
    assert state["current_favorite_id"] == 5


async def test_partial_frame_keeps_last_favourites(api: SoundLightTransport) -> None:
    first = pb2.Message(
        response=pb2.Response(
            settings=_settings_with_favorites(_favorite(1, "Night time"), current=1)
        )
    )
    await api._process_protobuf_message(api._conn_key(UID, "remote"), first.SerializeToString())
    partial = pb2.Message(response=pb2.Response(settings=pb2.Settings(volume=0.3)))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), partial.SerializeToString())
    state = api.get_device_state(UID)
    assert [item["name"] for item in state["favorites"]] == ["Night time"]
    assert state["current_favorite_id"] == 1


async def test_empty_favourites_list_is_reported(api: SoundLightTransport) -> None:
    settings = pb2.Settings()
    settings.favorites.SetInParent()
    message = pb2.Message(response=pb2.Response(settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())
    assert api.get_device_state(UID)["favorites"] == []


async def test_negative_current_favourite_means_none_active(api: SoundLightTransport) -> None:
    settings = pb2.Settings()
    settings.currentFavorite.id = -1
    message = pb2.Message(response=pb2.Response(settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())
    assert api.get_device_state(UID)["current_favorite_id"] is None


async def test_favourite_without_id_is_skipped_and_blank_name_falls_back(
    api: SoundLightTransport,
) -> None:
    settings = pb2.Settings()
    settings.favorites.favorites.add().name = "No id"
    blank = settings.favorites.favorites.add()
    blank.id.id = 8
    message = pb2.Message(response=pb2.Response(settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())
    assert api.get_device_state(UID)["favorites"] == [{"id": 8, "name": "Favorite 8"}]


async def test_state_query_requests_favourites(api: SoundLightTransport) -> None:
    api.ensure_websocket_connection = AsyncMock(return_value=True)
    api.wait_for_device_attached = AsyncMock(return_value=True)
    api._send_no_wait = AsyncMock()
    await api.send_ping_for_state(UID)
    raw = api._send_no_wait.call_args.args[1]
    query = pb2.Message.FromString(raw).request.getSettings
    assert query.favorites is True
    assert query.currentFavorite is True
    assert query.all is True


def test_facade_maps_favourites_onto_published_state() -> None:
    machine = NanitSoundLight.__new__(NanitSoundLight)
    machine._device_view = {
        "favorites": [
            {"id": 1, "name": "Night time", "sound_name": "White Noise", "volume": 0.4},
            {"id": 2, "name": "Nap"},
        ],
        "current_favorite_id": 2,
    }
    updates = machine._mapped_updates()
    assert updates["favorites_known"] is True
    assert updates["current_favorite_id"] == 2
    assert updates["favorites"] == (
        SoundLightFavorite(id=1, name="Night time", sound_name="White Noise", volume=0.4),
        SoundLightFavorite(id=2, name="Nap"),
    )


def _coordinator(state: SoundLightFullState | None, *, connected: bool = True) -> MagicMock:
    from tests.unit.test_sl_entities import _sl_coordinator

    coordinator = _sl_coordinator(state)
    coordinator.connected = connected
    coordinator.sound_light.async_set_favorite = AsyncMock()
    return coordinator


def _favs(*pairs: tuple[int, str]) -> tuple[SoundLightFavorite, ...]:
    return tuple(SoundLightFavorite(id=i, name=name) for i, name in pairs)


def test_duplicate_and_blank_names_get_unique_labels() -> None:
    labels = favorite_option_labels(
        (
            SoundLightFavorite(id=1, name="Night"),
            SoundLightFavorite(id=2, name="Night"),
            SoundLightFavorite(id=3, name="Nap"),
        )
    )
    assert labels == {"Night (1)": 1, "Night (2)": 2, "Nap": 3}


def test_favourite_select_unavailable_until_list_arrives() -> None:
    entity = NanitFavoriteSelect(_coordinator(None))
    assert entity.available is False
    assert entity.options == []
    assert entity.current_option is None

    empty = NanitFavoriteSelect(_coordinator(SoundLightFullState(favorites_known=True)))
    assert empty.available is False
    assert empty.options == []


def test_favourite_select_lists_names_and_active_favourite() -> None:
    state = SoundLightFullState(
        favorites=_favs((1, "Night time"), (2, "Nap")),
        favorites_known=True,
        current_favorite_id=2,
    )
    entity = NanitFavoriteSelect(_coordinator(state))
    assert entity.options == ["Night time", "Nap"]
    assert entity.current_option == "Nap"


def test_favourite_select_current_is_none_when_active_id_unmatched() -> None:
    state = SoundLightFullState(
        favorites=_favs((1, "Night time")),
        favorites_known=True,
        current_favorite_id=9,
    )
    entity = NanitFavoriteSelect(_coordinator(state))
    assert entity.current_option is None

    none_active = SoundLightFullState(
        favorites=_favs((1, "Night time")),
        favorites_known=True,
        current_favorite_id=None,
    )
    assert NanitFavoriteSelect(_coordinator(none_active)).current_option is None


def test_favourite_select_follows_rename_and_removal() -> None:
    coordinator = _coordinator(
        SoundLightFullState(
            favorites=_favs((1, "Night time"), (2, "Nap")),
            favorites_known=True,
            current_favorite_id=1,
        )
    )
    entity = NanitFavoriteSelect(coordinator)
    assert entity.current_option == "Night time"

    coordinator.data = SoundLightFullState(
        favorites=_favs((1, "Bedtime"), (3, "Morning")),
        favorites_known=True,
        current_favorite_id=1,
    )
    assert entity.options == ["Bedtime", "Morning"]
    assert entity.current_option == "Bedtime"


async def test_favourite_select_plays_favourite_by_id() -> None:
    state = SoundLightFullState(
        favorites=_favs((1, "Night time"), (2, "Nap")),
        favorites_known=True,
    )
    coordinator = _coordinator(state)
    entity = NanitFavoriteSelect(coordinator)
    entity.async_write_ha_state = MagicMock()

    await entity.async_select_option("Nap")

    coordinator.sound_light.async_set_favorite.assert_awaited_once_with(2)


async def test_favourite_select_rejects_unknown_option() -> None:
    state = SoundLightFullState(favorites=_favs((1, "Night time")), favorites_known=True)
    coordinator = _coordinator(state)
    entity = NanitFavoriteSelect(coordinator)

    with pytest.raises(HomeAssistantError) as excinfo:
        await entity.async_select_option("Gone")

    assert excinfo.value.translation_key == "sl_favorite_unknown"
    coordinator.sound_light.async_set_favorite.assert_not_called()


async def test_favourite_select_reports_transport_error() -> None:
    state = SoundLightFullState(favorites=_favs((1, "Night time")), favorites_known=True)
    coordinator = _coordinator(state)
    coordinator.sound_light.async_set_favorite.side_effect = NanitTransportError("boom")
    entity = NanitFavoriteSelect(coordinator)

    with pytest.raises(HomeAssistantError) as excinfo:
        await entity.async_select_option("Night time")

    assert excinfo.value.translation_key == "sl_favorite_failed"


async def test_select_setup_adds_sound_and_favourite_selects() -> None:
    speaker = MagicMock(coordinator=_coordinator(SoundLightFullState()))
    entry = MagicMock(runtime_data=MagicMock(cameras={}, speakers={"speaker_1": speaker}))
    async_add_entities = MagicMock()

    await select_platform.async_setup_entry(MagicMock(), entry, async_add_entities)

    entities = async_add_entities.call_args.args[0]
    assert sum(isinstance(e, NanitSoundSelect) for e in entities) == 1
    assert sum(isinstance(e, NanitFavoriteSelect) for e in entities) == 1


async def test_negative_favourite_id_is_skipped(api: SoundLightTransport) -> None:
    settings = _settings_with_favorites(
        _favorite(-1, "Sentinel"),
        _favorite(2, "Nap"),
    )
    message = pb2.Message(response=pb2.Response(settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())
    assert api.get_device_state(UID)["favorites"] == [{"id": 2, "name": "Nap"}]


def test_favourite_labels_are_sanitized_and_blank_after_sanitize_falls_back() -> None:
    labels = favorite_option_labels(
        (
            SoundLightFavorite(id=1, name="<b>Night time</b>"),
            SoundLightFavorite(id=2, name="<i></i>"),
            SoundLightFavorite(id=3, name="  Nap  "),
        )
    )
    assert labels == {"Night time": 1, "Favorite 2": 2, "Nap": 3}


def test_disambiguated_label_does_not_hide_literal_name() -> None:
    labels = favorite_option_labels(
        (
            SoundLightFavorite(id=1, name="Night"),
            SoundLightFavorite(id=2, name="Night"),
            SoundLightFavorite(id=3, name="Night (1)"),
        )
    )
    assert set(labels.values()) == {1, 2, 3}
    assert len(labels) == 3
    assert labels == {"Night (1)": 1, "Night (2)": 2, "Night (1) (3)": 3}


def test_literal_name_before_disambiguated_duplicate_stays_visible() -> None:
    labels = favorite_option_labels(
        (
            SoundLightFavorite(id=3, name="Night (1)"),
            SoundLightFavorite(id=1, name="Night"),
            SoundLightFavorite(id=2, name="Night"),
        )
    )
    assert labels == {"Night (1)": 3, "Night (1) (2)": 1, "Night (2)": 2}


async def test_unknown_favourite_error_sanitizes_option() -> None:
    state = SoundLightFullState(favorites=_favs((1, "Night time")), favorites_known=True)
    coordinator = _coordinator(state)
    entity = NanitFavoriteSelect(coordinator)

    with pytest.raises(HomeAssistantError) as excinfo:
        await entity.async_select_option("<b>Gone</b>")

    assert excinfo.value.translation_key == "sl_favorite_unknown"
    assert excinfo.value.translation_placeholders == {"option": "Gone"}


async def test_failed_favourite_error_sanitizes_option() -> None:
    state = SoundLightFullState(
        favorites=_favs((1, "<b>Night time</b>")),
        favorites_known=True,
    )
    coordinator = _coordinator(state)
    coordinator.sound_light.async_set_favorite.side_effect = NanitTransportError("boom")
    entity = NanitFavoriteSelect(coordinator)
    entity._labels = lambda: {"<b>Night time</b>": 1}  # type: ignore[method-assign]

    with pytest.raises(HomeAssistantError) as excinfo:
        await entity.async_select_option("<b>Night time</b>")

    assert excinfo.value.translation_key == "sl_favorite_failed"
    assert excinfo.value.translation_placeholders == {"option": "Night time"}
    coordinator.sound_light.async_set_favorite.assert_awaited_once_with(1)


def test_rollback_from_no_active_favourite_fires_state_update() -> None:
    """Rolling current_favorite_id back to unknown must notify listeners."""
    import dataclasses

    from tests.unit.test_sound_light import _make_sound_light

    sl = _make_sound_light()
    sl._device_view = {
        "favorites": [{"id": 1, "name": "Night time"}],
        "is_on": True,
        "current_favorite_id": 1,
    }
    sl._publish()
    sl._state = dataclasses.replace(sl.state, current_favorite_id=1)
    assert sl.state.current_favorite_id == 1

    events: list[SoundLightEventKind] = []
    sl.subscribe(lambda event: events.append(event.kind))
    sl._rollback_optimistic_state({"current_favorite_id": None})

    assert sl.state.current_favorite_id is None
    assert SoundLightEventKind.STATE_UPDATE in events


async def test_duplicate_favourite_ids_keep_the_first(api: SoundLightTransport) -> None:
    settings = _settings_with_favorites(
        _favorite(1, "Night time"),
        _favorite(1, "Night time again"),
        _favorite(2, "Nap"),
        _favorite(2, "Nap again"),
    )
    message = pb2.Message(response=pb2.Response(settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())
    assert api.get_device_state(UID)["favorites"] == [
        {"id": 1, "name": "Night time"},
        {"id": 2, "name": "Nap"},
    ]


async def test_favourites_list_is_capped(api: SoundLightTransport) -> None:
    settings = _settings_with_favorites(
        *(_favorite(i, f"Favourite {i}") for i in range(_MAX_FAVORITES + 5))
    )
    message = pb2.Message(response=pb2.Response(settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())
    favorites = api.get_device_state(UID)["favorites"]
    assert len(favorites) == _MAX_FAVORITES
    assert [item["id"] for item in favorites] == list(range(_MAX_FAVORITES))


async def _real_machine():
    import asyncio

    from tests.unit.test_sound_light import _make_sound_light, _mock_transport

    sl = _make_sound_light()
    api = _mock_transport(sl)

    async def flushed(machine):
        await asyncio.sleep(0.25)
        for task in list(machine._flush_tasks):
            await task

    return sl, api, flushed


async def test_light_off_then_favorite_does_not_send_brightness_zero() -> None:
    sl, api, flushed = await _real_machine()
    sl._device_view = {"is_on": True, "brightness": 0.5, "volume": 0.4}
    sl._publish()

    await sl.async_set_light_enabled(False)
    await sl.async_set_favorite(2)
    await flushed(sl)

    sent = api.send_control_command.await_args.kwargs
    assert sent.get("current_favorite_id") == 2
    assert "brightness" not in sent
    assert sent.get("is_on") is not False


async def test_favorite_keeps_waiting_power_on() -> None:
    sl, api, flushed = await _real_machine()
    await sl.async_set_favorite(2)
    await sl.async_set_power(True)
    await flushed(sl)

    sent = api.send_control_command.await_args.kwargs
    assert sent.get("current_favorite_id") == 2
    assert sent.get("is_on") is True


async def test_power_on_before_favorite_is_kept() -> None:
    sl, api, flushed = await _real_machine()
    await sl.async_set_power(True)
    await sl.async_set_favorite(2)
    await flushed(sl)

    sent = api.send_control_command.await_args.kwargs
    assert sent.get("current_favorite_id") == 2
    assert sent.get("is_on") is True


async def test_favorite_clears_earlier_volume_pin() -> None:
    sl, api, flushed = await _real_machine()
    sl._device_view = {"volume": 0.2, "current_favorite_id": 1, "is_on": True}
    sl._publish()

    await sl.async_set_volume(0.9)
    await flushed(sl)
    assert "volume" in sl._pinned_fields

    await sl.async_set_favorite(2)
    await flushed(sl)
    assert "volume" not in sl._pinned_fields

    api.get_device_state.return_value = {"volume": 0.5, "current_favorite_id": 2}
    sl._ingest_device_state()
    assert sl.state.volume == 0.5


async def test_later_volume_clears_favorite_pin() -> None:
    sl, api, flushed = await _real_machine()
    sl._device_view = {"volume": 0.5, "current_favorite_id": 1, "is_on": True}
    sl._publish()

    await sl.async_set_favorite(2)
    await flushed(sl)
    assert "current_favorite_id" in sl._pinned_fields

    await sl.async_set_volume(0.8)
    await flushed(sl)
    assert "current_favorite_id" not in sl._pinned_fields

    api.get_device_state.return_value = {"volume": 0.8, "current_favorite_id": None}
    sl._ingest_device_state()
    assert sl.state.current_favorite_id is None


async def test_real_async_set_favorite_sends_current_favorite_id() -> None:
    sl, api, flushed = await _real_machine()
    await sl.async_set_favorite(4)
    await flushed(sl)
    api.send_control_command.assert_awaited()
    assert api.send_control_command.await_args.kwargs.get("current_favorite_id") == 4


async def test_favorite_name_keeps_emoji_joiner(api: SoundLightTransport) -> None:
    settings = _settings_with_favorites(_favorite(3, "Family 👨\u200d👩\u200d👧"))
    message = pb2.Message(response=pb2.Response(settings=settings))
    await api._process_protobuf_message(api._conn_key(UID, "remote"), message.SerializeToString())
    assert api.get_device_state(UID)["favorites"] == [{"id": 3, "name": "Family 👨👩👧"}]


async def test_device_string_still_drops_nonprintable_track(api: SoundLightTransport) -> None:
    from custom_components.nanit.aionanit_sl.transport import _clean_device_string

    assert _clean_device_string("Family 👨\u200d👩\u200d👧") is None
    assert _clean_device_string("Brown Noise") == "Brown Noise"


async def test_diagnostics_redact_favorite_names() -> None:
    from dataclasses import asdict

    from homeassistant.components.diagnostics import async_redact_data

    from custom_components.nanit.diagnostics import TO_REDACT

    state = SoundLightFullState(
        favorites=(SoundLightFavorite(id=1, name="Leo night"),),
        favorites_known=True,
    )
    redacted = async_redact_data({"data": asdict(state)}, TO_REDACT)
    assert "Leo night" not in str(redacted)
    assert redacted["data"]["favorites"] == "**REDACTED**"


async def test_failed_favorite_rolls_back_dropped_brightness() -> None:
    sl, api, flushed = await _real_machine()
    sl._device_view = {"is_on": True, "brightness": 0.5}
    sl._publish()
    api.send_control_command.side_effect = ConnectionError("unreachable")

    await sl.async_set_light_enabled(False)
    await sl.async_set_favorite(2)
    await flushed(sl)

    sent = api.send_control_command.await_args.kwargs
    assert "brightness" not in sent
    assert sl.state.brightness == 0.5


async def test_favorite_drops_waiting_color() -> None:
    sl, api, flushed = await _real_machine()
    sl._device_view = {"is_on": True, "hue": 0.6, "saturation": 1.0}
    sl._publish()

    await sl.async_set_color(0.0, 1.0)
    await sl.async_set_favorite(1)
    await flushed(sl)

    sent = api.send_control_command.await_args.kwargs
    assert sent.get("current_favorite_id") == 1
    assert "color" not in sent


async def test_favorite_drops_waiting_volume() -> None:
    sl, api, flushed = await _real_machine()
    sl._device_view = {"is_on": True, "volume": 0.4}
    sl._publish()

    await sl.async_set_volume(0.3)
    await sl.async_set_favorite(2)
    await flushed(sl)

    sent = api.send_control_command.await_args.kwargs
    assert sent.get("current_favorite_id") == 2
    assert "volume" not in sent


async def test_favorite_drops_waiting_sound() -> None:
    sl, api, flushed = await _real_machine()
    sl._device_view = {"is_on": True, "current_sound": "Brown Noise"}
    sl._publish()

    await sl.async_set_sound_on(False)
    await sl.async_set_favorite(2)
    await flushed(sl)

    sent = api.send_control_command.await_args.kwargs
    assert sent.get("current_favorite_id") == 2
    assert "sound" not in sent


async def test_light_on_then_favorite_does_not_send_color() -> None:
    sl, api, flushed = await _real_machine()
    sl._device_view = {
        "is_on": True,
        "brightness": 0.4,
        "hue": 0.6,
        "saturation": 1.0,
    }
    sl._last_color = {"hue": 0.6, "saturation": 1.0}
    sl._publish()

    await sl.async_set_light_enabled(True)
    await sl.async_set_favorite(1)
    await flushed(sl)

    sent = api.send_control_command.await_args.kwargs
    assert sent.get("current_favorite_id") == 1
    assert "color" not in sent

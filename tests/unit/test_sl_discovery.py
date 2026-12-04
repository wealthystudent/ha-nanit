"""mDNS discovery of the Sound & Light LAN address (sl_discovery).

The resolved address receives the speaker's device token over trust-all TLS,
so these pin the filters that keep a spoofed or foreign advertisement from
getting it: the TXT `UID` must match, and only private IPv4 is accepted.
HA's zeroconf instance and the zeroconf service classes are faked.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from zeroconf import ServiceStateChange

from custom_components.nanit import sl_discovery

UID = "L151ABC1234567"
NAME = f"Nanit Light and Sound ({UID})._http._tcp.local."


class _FakeZeroconf:
    """Stands in for HA's zeroconf: a fake service registry and PTR cache.

    `services` maps an instance name to (TXT properties, addresses).
    `cached` names are returned by the PTR cache lookup (the fast path).
    `browsed` names are reported by the browser (the slow path).
    """

    def __init__(
        self,
        services: dict[str, tuple[dict[bytes, bytes | None], list[str]]],
        *,
        cached: list[str] | None = None,
        browsed: list[str] | None = None,
    ) -> None:
        self.services = services
        self.cached = cached or []
        self.browsed = browsed or []
        self.requested: list[str] = []
        self.browsers: list[_FakeBrowser] = []
        self.cache = SimpleNamespace(get_all_by_details=self._ptr_records)

    def _ptr_records(self, service_type: str, _type: int, _cls: int) -> list[SimpleNamespace]:
        assert service_type == "_http._tcp.local."
        return [SimpleNamespace(alias=name) for name in self.cached]

    def service_info(self, service_type: str, name: str) -> _FakeInfo:
        return _FakeInfo(self, name)

    def service_browser(self, zc: object, service_type: str, handlers: list) -> _FakeBrowser:
        browser = _FakeBrowser()
        self.browsers.append(browser)
        for name in self.browsed:
            for handler in handlers:
                handler(
                    zeroconf=zc,
                    service_type=service_type,
                    name=name,
                    state_change=ServiceStateChange.Added,
                )
        return browser


class _FakeInfo:
    def __init__(self, zc: _FakeZeroconf, name: str) -> None:
        self._zc = zc
        self._name = name
        self.properties: dict[bytes, bytes | None] = {}
        self._addresses: list[str] = []

    def _load(self) -> None:
        self.properties, self._addresses = self._zc.services[self._name]

    def load_from_cache(self, _zc: object) -> bool:
        if self._name in self._zc.cached:
            self._load()
            return True
        return False

    async def async_request(self, _zc: object, _timeout: int) -> bool:
        self._zc.requested.append(self._name)
        self._load()
        return True

    def parsed_addresses(self) -> list[str]:
        return list(self._addresses)


class _FakeBrowser:
    def __init__(self) -> None:
        self.cancelled = False

    async def async_cancel(self) -> None:
        self.cancelled = True


@pytest.fixture
def fake_zeroconf(monkeypatch):
    """Install a fake zeroconf. Call it with the services to advertise."""

    def install(services, **kwargs) -> _FakeZeroconf:
        fake = _FakeZeroconf(services, **kwargs)
        monkeypatch.setattr(
            "homeassistant.components.zeroconf.async_get_async_instance",
            AsyncMock(return_value=SimpleNamespace(zeroconf=fake)),
        )
        monkeypatch.setattr("zeroconf.asyncio.AsyncServiceInfo", fake.service_info)
        monkeypatch.setattr("zeroconf.asyncio.AsyncServiceBrowser", fake.service_browser)
        return fake

    monkeypatch.setattr(sl_discovery, "_BROWSE_POLL_INTERVAL", 0)
    return install


async def _resolve(hass: HomeAssistant, uid: str = UID) -> str | None:
    return await sl_discovery.make_local_host_resolver(hass)(uid)


async def test_resolves_private_ipv4_from_cache(hass: HomeAssistant, fake_zeroconf) -> None:
    fake = fake_zeroconf({NAME: ({b"UID": UID.encode()}, ["192.168.1.40"])}, cached=[NAME])

    assert await _resolve(hass) == "192.168.1.40"
    assert fake.requested == []  # served from the cache
    assert fake.browsers == []  # no browse needed


async def test_uid_match_ignores_case(hass: HomeAssistant, fake_zeroconf) -> None:
    fake_zeroconf({NAME: ({b"UID": UID.lower().encode()}, ["10.0.0.7"])}, cached=[NAME])

    assert await _resolve(hass, UID.upper()) == "10.0.0.7"


async def test_resolves_by_browsing_when_not_cached(hass: HomeAssistant, fake_zeroconf) -> None:
    fake = fake_zeroconf(
        {NAME: ({b"UID": UID.encode()}, ["192.168.1.40"])},
        browsed=["Some Printer._http._tcp.local.", NAME],
    )

    assert await _resolve(hass) == "192.168.1.40"
    assert fake.requested == [NAME]  # the printer never matched the uid
    assert fake.browsers[0].cancelled


async def test_rejects_public_address(hass: HomeAssistant, fake_zeroconf) -> None:
    """A spoofed record pointing off the LAN must not receive the device token."""
    fake = fake_zeroconf({NAME: ({b"UID": UID.encode()}, ["8.8.8.8"])}, cached=[NAME])

    assert await _resolve(hass) is None
    assert fake.browsers[0].cancelled


async def test_skips_public_address_for_a_private_one(hass: HomeAssistant, fake_zeroconf) -> None:
    fake_zeroconf(
        {NAME: ({b"UID": UID.encode()}, ["52.1.2.3", "192.168.1.40"])},
        cached=[NAME],
    )

    assert await _resolve(hass) == "192.168.1.40"


async def test_rejects_txt_uid_mismatch(hass: HomeAssistant, fake_zeroconf) -> None:
    """A name that merely contains the uid but advertises another UID is not ours."""
    fake_zeroconf({NAME: ({b"UID": b"L151OTHER000000"}, ["192.168.1.40"])}, cached=[NAME])

    assert await _resolve(hass) is None


async def test_accepts_advertisement_without_txt_uid(hass: HomeAssistant, fake_zeroconf) -> None:
    fake_zeroconf({NAME: ({}, ["192.168.1.40"])}, cached=[NAME])

    assert await _resolve(hass) == "192.168.1.40"


async def test_ipv6_only_resolves_to_none(hass: HomeAssistant, fake_zeroconf) -> None:
    fake_zeroconf(
        {NAME: ({b"UID": UID.encode()}, ["fe80::1", "fd00::40", "::ffff:192.168.1.40"])},
        cached=[NAME],
    )

    assert await _resolve(hass) is None


async def test_no_matching_service_resolves_to_none(hass: HomeAssistant, fake_zeroconf) -> None:
    fake = fake_zeroconf({}, browsed=["Some Printer._http._tcp.local."])

    assert await _resolve(hass) is None
    assert fake.requested == []
    assert fake.browsers[0].cancelled


async def test_slow_resolve_times_out_to_none(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-dead advertisement can't stall the transport's connect path."""
    monkeypatch.setattr(sl_discovery, "_RESOLVE_TIMEOUT", 0.05)

    async def never(_hass: HomeAssistant) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("homeassistant.components.zeroconf.async_get_async_instance", never)

    assert await asyncio.wait_for(_resolve(hass), timeout=2) is None


async def test_zeroconf_error_resolves_to_none(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "homeassistant.components.zeroconf.async_get_async_instance",
        AsyncMock(side_effect=RuntimeError("zeroconf not ready")),
    )

    assert await _resolve(hass) is None


async def test_import_failure_warns_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A zeroconf bump that drops the private constants warns once, not per connect."""
    monkeypatch.setattr(sl_discovery, "_zeroconf_import_warned", False)
    monkeypatch.setitem(sys.modules, "zeroconf.const", None)
    get_instance = AsyncMock()
    monkeypatch.setattr("homeassistant.components.zeroconf.async_get_async_instance", get_instance)

    with caplog.at_level(logging.WARNING, logger=sl_discovery.__name__):
        assert await _resolve(hass) is None
        assert await _resolve(hass) is None

    warnings = [r for r in caplog.records if r.name == sl_discovery.__name__]
    assert len(warnings) == 1
    assert "staying on the cloud relay" in warnings[0].getMessage()
    get_instance.assert_not_awaited()


def test_fake_matches_real_zeroconf_api() -> None:
    """Keep the fakes honest: the real classes still have what the code calls."""
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

    assert callable(AsyncServiceInfo.load_from_cache)
    assert callable(AsyncServiceInfo.async_request)
    assert callable(AsyncServiceInfo.parsed_addresses)
    assert callable(AsyncServiceBrowser.async_cancel)

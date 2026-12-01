"""mDNS discovery of the Sound & Light Machine's LAN address.

The speaker advertises an `_http._tcp.local.` mDNS service whose instance
name contains its uid and whose TXT properties carry `UID=<speaker_uid>`
(e.g. "Nanit Light and Sound (L151AMN2434018)" on port 442). A containerized
Home Assistant usually can't resolve `.local` names through libc (no
nss-mdns), so instead of resolving the deterministic `Nanit-<uid>.local`
hostname we browse for the service on HA's shared zeroconf instance and read
the device's IPv4 from it.

The resolver returned here is injected into the S&L transport, which treats
it as best-effort: any failure just leaves the device on the cloud relay.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections.abc import Awaitable, Callable, Iterable

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_SERVICE_TYPE = "_http._tcp.local."
# How long to browse for the service when it isn't already cached.
_BROWSE_POLLS = 30  # x interval = ~3s max
_BROWSE_POLL_INTERVAL = 0.1  # seconds
# Hard cap on one whole resolve. The per-name info requests can each block
# for seconds on a half-dead advertisement (PTR answered, SRV/A never), and
# the resolver runs inside the transport's connect path.
_RESOLVE_TIMEOUT = 8.0  # seconds
# Where a speaker on the home network can be. ipaddress's is_private also
# takes 0.0.0.0/8, loopback, 198.18.0.0/15, 240.0.0.0/4 and the
# documentation ranges, none of which is a speaker on the LAN.
_LAN_NETWORKS = tuple(
    ipaddress.IPv4Network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
)

# One-shot flag so a broken zeroconf import warns once, not per connect.
_zeroconf_import_warned = False


def make_local_host_resolver(
    hass: HomeAssistant,
) -> Callable[[str], Awaitable[str | None]]:
    """Build an async resolver: speaker_uid -> LAN IPv4 (or None)."""

    async def _resolve(speaker_uid: str) -> str | None:
        try:
            async with asyncio.timeout(_RESOLVE_TIMEOUT):
                return await _resolve_local_host(hass, speaker_uid)
        except TimeoutError:
            _LOGGER.debug("mDNS resolve for S&L %s timed out", speaker_uid)
            return None

    return _resolve


def _is_lan_ipv4(addr: str) -> bool:
    """Return True if addr is an IPv4 address in a private LAN range."""
    try:
        ip = ipaddress.IPv4Address(addr)
    except ValueError:
        return False
    return any(ip in net for net in _LAN_NETWORKS)


def _pick_lan_ipv4(addrs: Iterable[str], speaker_uid: str) -> str | None:
    """Return the first LAN IPv4 in addrs, preferring a routable one.

    A 169.254 address is used only when nothing else fits: a record can still
    list a cached AutoIP address next to the one DHCP gave later.
    """
    link_local: str | None = None
    for addr in addrs:
        if "." not in addr or ":" in addr:  # IPv4 only
            continue
        if not _is_lan_ipv4(addr):
            # The resolved address receives the per-device token over
            # trust-all TLS; a spoofed record must not be able to route that
            # off the local network.
            _LOGGER.debug("Ignoring non-LAN mDNS address %s for S&L %s", addr, speaker_uid)
            continue
        if ipaddress.IPv4Address(addr).is_link_local:
            if link_local is None:
                link_local = addr
            continue
        return addr
    return link_local


async def _resolve_local_host(hass: HomeAssistant, speaker_uid: str) -> str | None:
    """Resolve the speaker's LAN IPv4 via HA's zeroconf, matched by uid.

    Returns None on any failure, leaving the device on the cloud relay.
    """
    global _zeroconf_import_warned
    try:
        from homeassistant.components import zeroconf as ha_zeroconf
        from zeroconf import ServiceStateChange
        from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo
        from zeroconf.const import _CLASS_IN, _TYPE_PTR
    except ImportError as err:
        # _CLASS_IN/_TYPE_PTR are private zeroconf API, so a zeroconf bump
        # could remove them. Warn once (not per connect attempt), otherwise
        # the local transport would silently vanish and every send would
        # ride the laggy relay.
        if not _zeroconf_import_warned:
            _zeroconf_import_warned = True
            _LOGGER.warning(
                "zeroconf internals unavailable (%s); the S&L local (LAN) "
                "connection is disabled, staying on the cloud relay",
                err,
            )
        return None

    try:
        aiozc = await ha_zeroconf.async_get_async_instance(hass)
        zc = aiozc.zeroconf
        uid = speaker_uid.lower()

        async def _ipv4_for(name: str) -> str | None:
            info = AsyncServiceInfo(_SERVICE_TYPE, name)
            if not info.load_from_cache(zc):
                await info.async_request(zc, 3000)
            # The speaker's TXT record carries UID=<speaker_uid>; when the
            # advertisement has a UID at all, require an exact match so a
            # name-substring coincidence can't hand back another device.
            txt_uid = (info.properties or {}).get(b"UID")
            if txt_uid is not None and txt_uid.decode("utf-8", "replace").lower() != uid:
                return None
            addr = _pick_lan_ipv4(info.parsed_addresses(), speaker_uid)
            if addr is not None:
                _LOGGER.debug("Resolved S&L %s -> %s via mDNS", speaker_uid, addr)
            return addr

        # Fast path: a matching service already in HA's zeroconf cache.
        for rec in zc.cache.get_all_by_details(_SERVICE_TYPE, _TYPE_PTR, _CLASS_IN):
            name = getattr(rec, "alias", None)
            if name and uid in name.lower():
                ip = await _ipv4_for(name)
                if ip:
                    return ip

        # Otherwise browse _http._tcp briefly and match as instances appear.
        seen: set[str] = set()

        def _on_change(
            zeroconf: object,
            service_type: str,
            name: str,
            state_change: object,
        ) -> None:
            if state_change is not ServiceStateChange.Removed and uid in name.lower():
                seen.add(name)

        browser = AsyncServiceBrowser(zc, _SERVICE_TYPE, handlers=[_on_change])
        try:
            for _ in range(_BROWSE_POLLS):
                await asyncio.sleep(_BROWSE_POLL_INTERVAL)
                for name in list(seen):
                    ip = await _ipv4_for(name)
                    if ip:
                        return ip
        finally:
            await browser.async_cancel()

        _LOGGER.debug("mDNS: no _http._tcp service matched S&L uid %s", speaker_uid)
        return None
    except Exception as err:  # noqa: BLE001 (local discovery is best-effort)
        _LOGGER.debug("mDNS resolve error for S&L %s: %s", speaker_uid, err)
        return None

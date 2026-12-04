"""Tests for the S&L mDNS LAN address checks."""

from __future__ import annotations

import pytest

from custom_components.nanit.sl_discovery import _is_lan_ipv4, _pick_lan_ipv4

SPEAKER_UID = "L151ABC1234567"


@pytest.mark.parametrize(
    "addr",
    ["10.0.0.5", "172.16.0.1", "172.31.255.254", "192.168.1.20", "169.254.10.10"],
)
def test_lan_ipv4_accepts_private_lan_ranges(addr: str) -> None:
    assert _is_lan_ipv4(addr)


@pytest.mark.parametrize(
    "addr",
    [
        "0.0.0.0",
        "127.0.0.1",
        "198.18.0.5",
        "240.0.0.1",
        "255.255.255.255",
        "192.0.2.10",
        "198.51.100.10",
        "203.0.113.10",
        "100.64.0.1",
        "172.32.0.1",
        "8.8.8.8",
        "fe80::1",
        "not-an-ip",
    ],
)
def test_lan_ipv4_rejects_everything_else(addr: str) -> None:
    assert not _is_lan_ipv4(addr)


@pytest.mark.parametrize(
    ("addrs", "expected"),
    [
        (["169.254.10.10", "192.168.1.20"], "192.168.1.20"),
        (["169.254.10.10", "fe80::1", "10.0.0.5", "192.168.1.20"], "10.0.0.5"),
        (["198.18.0.5", "169.254.10.10", "169.254.20.20"], "169.254.10.10"),
        (["198.18.0.5", "240.0.0.1", "fe80::1"], None),
        ([], None),
    ],
)
def test_pick_lan_ipv4_prefers_a_routable_lan_address_over_link_local(
    addrs: list[str], expected: str | None
) -> None:
    assert _pick_lan_ipv4(addrs, SPEAKER_UID) == expected

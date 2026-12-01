"""Tests for sanitize_name utility."""

from __future__ import annotations

import re

import pytest

from custom_components.nanit.sanitize import (
    device_string,
    display_name,
    markdown_text,
    sanitize_name,
)

pytestmark = [
    pytest.mark.filterwarnings("ignore::pytest.PytestRemovedIn9Warning"),
]


def test_plain_name_unchanged() -> None:
    assert sanitize_name("Nursery") == "Nursery"


def test_strips_script_tag() -> None:
    assert sanitize_name('<script>alert("xss")</script>') == 'alert("xss")'


def test_strips_img_onerror() -> None:
    assert sanitize_name("<img src=x onerror=alert(1)>") == ""


def test_strips_nested_tags() -> None:
    assert sanitize_name("<b><i>Baby</i></b> Room") == "Baby Room"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Mom & Dad", "Mom & Dad"),
        ("Zoë O'Brien", "Zoë O'Brien"),
        ('The "Big" Room', 'The "Big" Room'),
        ("A & B < C", "A & B < C"),
    ],
)
def test_plain_text_is_not_escaped(raw: str, expected: str) -> None:
    assert sanitize_name(raw) == expected


def test_pre_encoded_entities_are_decoded() -> None:
    assert sanitize_name("A &amp; B") == "A & B"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("&lt;script&gt;alert(1)&lt;/script&gt;Nursery", "alert(1)Nursery"),
        ("&amp;lt;b&amp;gt;Nursery&amp;lt;/b&amp;gt;", "Nursery"),
        ("&#60;img src=x onerror=alert(1)&#62;Nursery", "Nursery"),
    ],
)
def test_encoded_tags_are_stripped(raw: str, expected: str) -> None:
    """Entities are decoded before the tag strip, so encoded tags never survive."""
    assert sanitize_name(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "<<b>img src=x onerror=alert(1)>",
        "<scr<b>ipt>alert(1)</scr<b>ipt>",
    ],
)
def test_tags_hidden_inside_tags_never_come_back(raw: str) -> None:
    """Stripping a nested tag can't leave a live tag behind."""
    assert not re.search(r"<[^>]+>", sanitize_name(raw))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<img src=x onerror=alert(1)", "< img src=x onerror=alert(1)"),
        ("</div", "< /div"),
        ("<!-- x", "< !-- x"),
        ("Baby <3", "Baby <3"),
        ("1 < 2", "1 < 2"),
    ],
)
def test_unclosed_tag_opener_is_defused(raw: str, expected: str) -> None:
    """A leftover "<" that could open a tag gets a space; other "<" stay as typed."""
    assert sanitize_name(raw) == expected


def test_collapses_whitespace() -> None:
    assert sanitize_name("  Baby   Room  ") == "Baby Room"


def test_empty_string() -> None:
    assert sanitize_name("") == ""


def test_unicode_preserved() -> None:
    assert sanitize_name("Bébé's Room 🍼") == "Bébé's Room 🍼"


def test_none_returns_empty() -> None:
    assert sanitize_name(None) == ""


def test_display_name_with_valid_name() -> None:
    assert display_name("Nursery", "abc12345") == "Nursery"


def test_display_name_with_none_falls_back_to_uid() -> None:
    assert display_name(None, "abc12345-6789") == "Baby abc12345"


def test_display_name_with_empty_falls_back_to_uid() -> None:
    assert display_name("", "abc12345-6789") == "Baby abc12345"


def test_display_name_with_html_only_falls_back_to_uid() -> None:
    assert display_name("<script></script>", "abc12345") == "Baby abc12345"


def test_markdown_text_leaves_a_plain_name() -> None:
    assert markdown_text("Nursery 2") == "Nursery 2"


def test_markdown_text_breaks_links_and_images() -> None:
    # A name set in the Nanit app, shown in a repair or options description.
    name = sanitize_name(
        "Emma ![x](https://attacker.example/p.png) [Fix now](https://attacker.example/login)"
    )
    shown = markdown_text(name)
    assert "](" not in shown
    assert "![" not in shown
    assert "https://" not in shown
    assert re.sub(r"\\(.)", r"\1", shown) == name


def test_markdown_text_escapes_every_ascii_punctuation() -> None:
    punctuation = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
    assert markdown_text(punctuation) == "".join("\\" + c for c in punctuation)
    assert markdown_text("Bébé 🍼") == "Bébé 🍼"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("4.1.0", "4.1.0"),
        ("v" * 100, "v" * 64),
        ("", None),
        ("   ", None),
        ("4.1\x00", None),
        (None, None),
        (41, None),
    ],
)
def test_device_string(value: object, expected: str | None) -> None:
    assert device_string(value) == expected

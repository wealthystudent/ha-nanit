"""Input sanitization — strip XSS vectors from API-provided names.

See docs/SECURITY_AUDIT_CHECKLIST.md §7 (XSS) and §3 (Input Validation).
"""

from __future__ import annotations

import html
import re

_HTML_TAG_RE = re.compile(r"<[^>]+>")
# A "<" that a browser would read as the start of a tag, comment or end tag.
_TAG_OPENER_RE = re.compile(r"<(?=[A-Za-z/!?])")
# ASCII punctuation, which Markdown lets a backslash escape.
_MARKDOWN_PUNCTUATION_RE = re.compile(r"([!-/:-@\[-`{-~])")


def sanitize_name(value: str | None) -> str:
    """Strip HTML tags from an API-provided or typed name, leaving plain text.

    Prevents stored XSS via baby/camera names controlled by the Nanit API.
    The result is plain text, not HTML: Home Assistant and the card render
    names as text, and markdown surfaces (repairs, flow text) get no tags
    because they are stripped here. Entities are decoded first, so an
    encoded tag such as ``&lt;script&gt;`` is stripped too. A ``<`` left
    over that could still open a tag (an unclosed ``<img src=x ...``) gets
    a space after it, so it stays text even if a name is later dropped
    into HTML. ``Baby <3`` is left alone.
    """
    if not value:
        return ""
    cleaned = value
    # Decode nested encodings (e.g. "&amp;lt;") before stripping tags.
    for _ in range(3):
        decoded = html.unescape(cleaned)
        if decoded == cleaned:
            break
        cleaned = decoded
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = _TAG_OPENER_RE.sub("< ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def display_name(value: str | None, uid: str) -> str:
    """Return a sanitized display name with a UID-based fallback for unnamed babies."""
    name = sanitize_name(value)
    return name if name else f"Baby {uid[:8]}"


def markdown_text(value: str) -> str:
    """Escape a name for text rendered as Markdown (repair and flow descriptions).

    Names come from the Nanit app, so without this one could add a link or
    an image that loads from any host. Every ASCII punctuation character is
    escaped, which also stops bare URLs and emails from becoming links.
    Entity and device names render as text and must not go through this.
    """
    return _MARKDOWN_PUNCTUATION_RE.sub(r"\\\1", value)


def speaker_display_name(value: str | None, uid: str) -> str:
    """Return a sanitized speaker name with a UID-based fallback for unnamed machines."""
    name = sanitize_name(value)
    return name if name else f"Sound & Light {uid[:8]}"


def device_string(value: object, max_len: int = 64) -> str | None:
    """Clamp a device-reported string such as a firmware version, None if unusable."""
    # Mirrors aionanit_sl.transport._clean_device_string, which stays self-contained.
    if not isinstance(value, str):
        return None
    value = value[:max_len]
    return value if value.isprintable() and value.strip() else None

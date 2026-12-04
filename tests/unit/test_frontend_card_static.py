"""Card checks the DOM tests in frontend/test can't make: CSS and the build config."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = ROOT / "frontend" / "src"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_card_build_fails_on_type_errors() -> None:
    """A type error must stop the bundle build instead of only warning."""
    rollup = _read(ROOT / "frontend" / "rollup.config.mjs")

    assert "typescript({ noEmitOnError: true })" in rollup


def test_card_styles_force_stable_stream_aspect_ratio() -> None:
    """The stream area should reserve 16:9 space even before video internals load."""
    styles = _read(SRC_DIR / "styles.ts")

    assert ".stream-wrap" in styles
    assert "aspect-ratio: 16 / 9" in styles
    assert ".stream-click ha-camera-stream" in styles


def test_card_styles_show_keyboard_focus() -> None:
    """Keyboard focus must be visible, including on the sliders."""
    styles = _read(SRC_DIR / "styles.ts")
    slider = styles.split('.nanit-slider input[type="range"] {', 1)[1].split("}", 1)[0]

    assert "outline" not in slider
    for selector in (
        ".wifi-btn:focus-visible",
        ".power-btn:focus-visible",
        ".icon-btn:focus-visible",
        ".source-icon:focus-visible",
        ".pill:focus-visible",
        '.nanit-slider input[type="range"]:focus-visible',
        ".stream-click:focus-visible::after",
    ):
        assert selector in styles


def test_editor_switch_names_are_visually_hidden() -> None:
    """The text that names each ha-switch is for screen readers only."""
    editor = _read(SRC_DIR / "nanit-card-editor.ts")
    sr_only = editor.split(".sr-only {", 1)[1].split("}", 1)[0]

    for rule in ("position: absolute;", "width: 1px;", "height: 1px;", "overflow: hidden;"):
        assert rule in sr_only

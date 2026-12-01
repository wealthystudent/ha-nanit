"""Tests for Nanit card semantic sensor override support."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = ROOT / "frontend" / "src"
BUNDLE = ROOT / "custom_components" / "nanit" / "frontend" / "nanit-card.js"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_card_config_exposes_temperature_and_humidity_override_fields() -> None:
    """The card config contract should expose semantic sensor entity overrides."""
    types = _read(SRC_DIR / "types.ts")

    assert "temperature_entity_id?: string;" in types
    assert "humidity_entity_id?: string;" in types


def test_sensor_overlay_prefers_semantic_override_entities() -> None:
    """The overlay renderer should prefer semantic config overrides over discovered entities."""
    card = _read(SRC_DIR / "nanit-card.ts")

    assert "this._config.temperature_entity_id || entities.temperature" in card
    assert "this._config.humidity_entity_id || entities.humidity" in card
    assert "_renderSensorOverlays(entities" in card


def test_visual_editor_includes_semantic_override_entity_pickers() -> None:
    """The visual editor should expose optional semantic override pickers."""
    editor = _read(SRC_DIR / "nanit-card-editor.ts")

    assert '"temperature_entity_id"' in editor
    assert '"humidity_entity_id"' in editor
    assert "Temperature Entity Override" in editor
    assert "Humidity Entity Override" in editor


def test_bundled_card_contains_semantic_override_support() -> None:
    """The shipped bundle should include the override logic after frontend build."""
    bundle = _read(BUNDLE)

    assert "temperature_entity_id" in bundle
    assert "humidity_entity_id" in bundle


def test_card_source_contains_stream_liveness_watchdog() -> None:
    """The card should continuously monitor live video progress and remount frozen streams."""
    card = _read(SRC_DIR / "nanit-card.ts")

    assert "STREAM_STALL_TICKS" in card
    assert "_findStreamVideo" in card
    assert "ha-hls-player, ha-web-rtc-player" in card
    assert "video.currentTime > this._lastVideoTime" in card
    assert "if (!this._sawProgress)" in card
    assert "this._streamHealthy = false" in card
    assert "_reloadStream" in card
    assert "data-stream-epoch" in card


def test_card_source_requests_backend_stream_reset_before_recovery_remount() -> None:
    """Frontend recovery should clear HA's cached backend stream before remounting."""
    card = _read(SRC_DIR / "nanit-card.ts")

    assert "STREAM_STARTUP_RELOAD_TICKS" in card
    assert "_recoverStream" in card
    assert 'callService("nanit", "reset_stream"' in card
    assert "async _recoverStream" in card
    assert "_requestBackendStreamReset()" in card
    assert "this._reloadStream();" in card
    assert "_scheduleBackendRecoveryFallback()" in card
    assert "reload_config_entry" not in card


def test_backend_recovery_uses_media_health_not_loader_visibility() -> None:
    """A black player shell must not suppress the backend recovery fallback."""
    card = _read(SRC_DIR / "nanit-card.ts")

    assert "_streamHealthy" in card
    assert (
        "if (this._streamHealthy || this._backendRecoveryInFlight || this._isOutOfView()) return;"
        in card
    )
    assert "if (this._streamLoaded || this._backendRecoveryInFlight) return;" not in card
    visual_ready_block = card.split("if (!this._streamLoaded && video.readyState >= 2)", 1)[
        1
    ].split("}", 1)[0]
    assert "_clearBackendRecoveryFallback" not in visual_ready_block


def _method(card: str, signature: str) -> str:
    """Return the source of one card method, up to the next one."""
    return card.split(signature, 1)[1].split("\n  private ", 1)[0]


def test_backend_recovery_fallback_is_not_pushed_back_by_later_recoveries() -> None:
    """Recoveries come faster than the fallback, so a pending fallback must be kept."""
    card = _read(SRC_DIR / "nanit-card.ts")
    schedule = _method(card, "private _scheduleBackendRecoveryFallback(): void {")

    assert "if (this._backendRecoveryFallback !== undefined) return;" in schedule
    assert "this._clearBackendRecoveryFallback();" not in schedule
    # The reset remounts the player even during the reload backoff.
    assert "this._reloadStream(false);" in schedule


def test_backend_resets_back_off_until_the_stream_plays_again() -> None:
    """One viewer with a bad network must not reset the shared stream every minute."""
    card = _read(SRC_DIR / "nanit-card.ts")
    schedule = _method(card, "private _scheduleBackendRecoveryFallback(): void {")
    spacing = _method(card, "private _backendResetSpacing(): number {")
    healthy = card.split("++this._healthyTicks >= STREAM_HEALTHY_RESET_TICKS) {", 1)[1].split(
        "}", 1
    )[0]

    assert "STREAM_BACKEND_RESET_MAX_SPACING_MS = 900000" in card
    assert "STREAM_BACKEND_RESET_MIN_SPACING_MS * 2 ** doublings" in spacing
    assert "STREAM_BACKEND_RESET_MAX_SPACING_MS" in spacing
    assert "now - this._lastBackendResetAt < this._backendResetSpacing()" in schedule
    assert "this._backendResetStreak += 1;" in schedule
    assert "this._backendResetStreak = 0;" in healthy
    # The integration skips it within a minute of a reset or a stream start.
    assert "skip_if_recent: true" in _method(card, "private _requestBackendStreamReset()")


def test_route_change_remount_drops_a_pending_backend_reset() -> None:
    """A reset pending from the old route must not hit the new stream's warmup."""
    card = _read(SRC_DIR / "nanit-card.ts")
    route_change = card.split("if ((fellBack && !this._sawFrame) || movedLocal) {", 1)[1].split(
        "return;", 1
    )[0]

    assert "this._clearBackendRecoveryFallback();" in route_change
    assert "this._reloadStream(false);" in route_change


def test_reload_cooldown_clears_startup_strikes() -> None:
    """Startup strikes left high in the cooldown would recover on every tick."""
    card = _read(SRC_DIR / "nanit-card.ts")
    cooldown = card.split("if (now < this._cooldownUntil) {", 1)[1].split("}", 1)[0]

    assert "this._stallStrikes = 0;" in cooldown
    assert "this._startupStrikes = 0;" in cooldown


def test_watchdog_pauses_while_the_stream_is_out_of_view() -> None:
    """A hidden page or a card off screen must not remount or reset the shared stream."""
    card = _read(SRC_DIR / "nanit-card.ts")
    liveness = _method(card, "private _checkStreamLiveness(): void {")

    assert "return document.hidden || !this._inView;" in card
    assert "IntersectionObserver" in card
    assert "if (this._isOutOfView()) {" in liveness
    assert liveness.index("_isOutOfView") < liveness.index("_reloadStream")
    assert "if (this._isOutOfView()) return;" in card.split("_recoverStreamOnResume = ", 1)[1]
    view_change = card.split("private _onViewChange = ", 1)[1].split("\n  };", 1)[0]
    assert "e.target === this._viewTarget" in view_change
    assert "if (this._inView && !wasInView) this._recoverStreamOnResume();" in view_change


def test_card_finds_controls_by_translation_key_before_entity_id() -> None:
    """A renamed power switch must still be found, or a sleeping camera looks on."""
    utils = _read(SRC_DIR / "utils.ts")

    assert 'reg?.platform === "nanit" && reg.translation_key' in utils
    for key in ("camera_power", "night_light", "sound_machine", "wifi_ssid"):
        assert f'hasNanitKey(hass, eid, "{key}", suffix.endsWith("_{key}")' in utils


def test_card_skips_renders_for_unrelated_hass_updates() -> None:
    """Only hass changes to the card's own entities or the registry re-render it."""
    card = _read(SRC_DIR / "nanit-card.ts")
    utils = _read(SRC_DIR / "utils.ts")

    assert "protected shouldUpdate(changedProps: PropertyValues): boolean {" in card
    assert "oldHass.entities !== this.hass.entities" in card
    assert "oldHass.states[eid] !== this.hass.states[eid]" in card
    assert "if (this.hasUpdated) this.requestUpdate();" in card
    assert "new WeakMap<object, Map<string, string[]>>()" in utils


def test_card_registers_once_when_the_bundle_loads_twice() -> None:
    """A second copy of the bundle must not throw, and says it lost to the first."""
    card = _read(SRC_DIR / "nanit-card.ts")
    editor = _read(SRC_DIR / "nanit-card-editor.ts")
    bundle = _read(BUNDLE)

    assert "@customElement" not in card
    assert "@customElement" not in editor
    assert 'if (customElements.get("nanit-card")) {\n  console.info(' in card
    assert 'customElements.define("nanit-card", NanitCard);' in card
    assert 'if (!customElements.get("nanit-card-editor")) {' in editor
    assert 'window.customCards.some((card) => card.type === "nanit-card")' in card
    assert 'customElements.get("nanit-card")' in bundle
    assert 'customElements.get("nanit-card-editor")' in bundle


def test_card_build_fails_on_type_errors() -> None:
    """A type error must stop the bundle build instead of only warning."""
    rollup = _read(ROOT / "frontend" / "rollup.config.mjs")

    assert "typescript({ noEmitOnError: true })" in rollup


def test_bundled_card_requests_backend_stream_reset_before_recovery_remount() -> None:
    """The shipped bundle should include the lighter Nanit stream reset service."""
    bundle = _read(BUNDLE)

    assert "reset_stream" in bundle
    assert "reload_config_entry" not in bundle


def test_card_source_recovers_stream_on_page_resume() -> None:
    """Mobile/browser resume should observe first and only recover if still unhealthy."""
    card = _read(SRC_DIR / "nanit-card.ts")

    assert "visibilitychange" in card
    assert "pageshow" in card
    assert "focus" not in card
    assert "_recoverStreamOnResume" in card
    assert "STREAM_VISUAL_READY_SELECTORS" in card
    assert "_hasVisualStreamElement" in card
    assert "Connecting video" not in card
    assert "stream-loader.connecting" not in card
    assert "const hasVisualStream = this._hasVisualStreamElement(streamEl)" in card
    assert "STREAM_VISUAL_STARTUP_RELOAD_TICKS = 30" in card
    assert "this._streamLoaded = true" in card
    assert "STREAM_STARTUP_RELOAD_TICKS = 15" in card
    assert "STREAM_BACKEND_RESET_FALLBACK_MS = 20000" in card
    assert "STREAM_BACKEND_RESET_MIN_SPACING_MS = 45000" in card
    assert "this._scheduleBackendRecoveryFallback()" in card
    assert (
        "this._reloadStream()"
        not in card.split("private _recoverStreamOnResume", 1)[1].split(
            ";\n\n  private _reloadStream", 1
        )[0]
    )


def test_card_styles_force_stable_stream_aspect_ratio() -> None:
    """The stream area should reserve 16:9 space even before video internals load."""
    styles = _read(SRC_DIR / "styles.ts")

    assert ".stream-wrap" in styles
    assert "aspect-ratio: 16 / 9" in styles
    assert ".stream-click ha-camera-stream" in styles


def test_card_source_resets_stream_bookkeeping_whenever_camera_turns_off() -> None:
    """Power-off cleanup must not depend on the stream having reached loaded state."""
    card = _read(SRC_DIR / "nanit-card.ts")

    assert "if (!cameraOn)" in card
    assert "_resetStreamState" in card
    assert "this._streamMountedAt = 0" in card
    assert "this._watchedEpoch = -1" in card


def test_card_does_not_treat_unavailable_power_as_camera_off() -> None:
    """A stale/unavailable power entity must not collapse the stream as off."""
    card = _read(SRC_DIR / "nanit-card.ts")

    assert 'state !== "off"' in card


def test_bundled_card_resets_stream_bookkeeping_whenever_camera_turns_off() -> None:
    """The shipped bundle should contain unconditional power-off stream cleanup."""
    bundle = _read(BUNDLE)

    assert "_resetStreamState" in bundle
    assert "_watchedEpoch=-1" in bundle


def test_bundled_card_contains_stream_liveness_watchdog() -> None:
    """The shipped bundle should include stream remount markers after frontend build."""
    bundle = _read(BUNDLE)

    assert "data-stream-epoch" in bundle
    assert "ha-hls-player, ha-web-rtc-player" in bundle

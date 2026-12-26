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
    assert "if (this._streamHealthy || this._backendRecoveryInFlight) return;" in card
    assert "if (this._streamLoaded || this._backendRecoveryInFlight) return;" not in card
    visual_ready_block = card.split("if (!this._streamLoaded && video.readyState >= 2)", 1)[
        1
    ].split("}", 1)[0]
    assert "_clearBackendRecoveryFallback" not in visual_ready_block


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


def test_webrtc_stall_is_judged_on_decoded_frames() -> None:
    """A MediaStream's currentTime runs on the wall clock, so a frozen WebRTC view needs frames."""
    card = _read(SRC_DIR / "nanit-card.ts")
    bundle = _read(BUNDLE)

    assert "if (this._videoProgressed(video))" in card
    assert "getVideoPlaybackQuality().totalVideoFrames" in card
    assert "if (framesMoved || frames > 0) this._frameCountMoves = true;" in card
    assert "return this._frameCountMoves ? framesMoved : timeMoved;" in card
    hidden_branch, visible = card.split("if (document.hidden) {", 1)[1].split(
        "return timeMoved;", 1
    )
    # The visible verdict reads its own count, not the hidden branch's.
    assert "const frames = video.getVideoPlaybackQuality().totalVideoFrames;" in visible
    assert (
        "this._lastFrameCount = video.getVideoPlaybackQuality().totalVideoFrames;" in hidden_branch
    )
    # The bundle is the build of this source: the frame count and the hidden-tab check.
    assert "totalVideoFrames" in bundle
    assert bundle.count("document.hidden") >= 2
    assert "===this._frameVideo&&(this._lastFrameCount=" in bundle


def test_the_first_frames_of_a_new_or_restarted_source_are_progress() -> None:
    """Neither the -1 of a new <video> nor a count that starts over may hide a picture (#254)."""
    progressed = _read(SRC_DIR / "nanit-card.ts").split("private _videoProgressed(", 1)[1]
    assert (
        "const counted = frames < this._lastFrameCount ? 0 : Math.max(this._lastFrameCount, 0);"
        in progressed
    )
    assert "const framesMoved = frames > counted;" in progressed
    assert "<this._lastFrameCount?0:Math.max(this._lastFrameCount,0)" in _read(BUNDLE)


def test_a_swapped_video_starts_its_own_time_baseline() -> None:
    """A new clock (a swapped <video> or a restarted source) starts near 0, below the old position."""
    card = _read(SRC_DIR / "nanit-card.ts")
    bundle = _read(BUNDLE)

    progressed = card.split("private _videoProgressed(", 1)[1].split("const timeMoved", 1)[0]
    new_video, went_back = progressed.split("} else if (", 1)
    assert "if (video !== this._timeVideo) {" in new_video
    assert "this._lastVideoTime = 0;" in new_video
    assert went_back.startswith(
        "video.currentTime + STREAM_PROGRESS_EPSILON < this._lastVideoTime)"
    )
    assert "this._lastVideoTime = video.currentTime;" in went_back
    # Both stream resets forget the video, and the resume probe claims the one it reads.
    assert card.count("this._timeVideo = undefined;") == 2
    resume = card.split("pre-suspend history must not", 1)[1].split("_resumeProbeUntil", 1)[0]
    assert "this._timeVideo = video;" in resume
    assert "!==this._timeVideo?(this._timeVideo=" in bundle
    assert ".currentTime+.05<this._lastVideoTime&&(this._lastVideoTime=" in bundle

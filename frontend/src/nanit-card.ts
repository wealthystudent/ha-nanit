import { LitElement, html, nothing, type PropertyValues, type TemplateResult } from "lit";
import { property, state } from "lit/decorators.js";
import { keyed } from "lit/directives/keyed.js";
import type { HomeAssistant, NanitCardConfig, NanitEntities } from "./types";
import { resolveEntities, isEntityAvailable, getDeviceName } from "./utils";
import { cardStyles } from "./styles";
import "./nanit-card-editor";

const STREAM_WATCHDOG_INTERVAL_MS = 1000;
const STREAM_STARTUP_RELOAD_TICKS = 15;
const STREAM_VISUAL_STARTUP_RELOAD_TICKS = 30;
const STREAM_STALL_TICKS = 8;
const STREAM_MAX_RELOADS = 3;
const STREAM_RELOAD_COOLDOWN_MS = 60000;
const STREAM_HEALTHY_RESET_TICKS = 10;
const STREAM_PROGRESS_EPSILON = 0.05;
// A cold RTMPS→HLS pipeline through the Nanit cloud regularly needs >10s to
// first frame; resetting the backend before that destroys the warmup and can
// loop forever. Wait longer, and never fire two backend resets close together.
const STREAM_BACKEND_RESET_FALLBACK_MS = 20000;
const STREAM_BACKEND_RESET_MIN_SPACING_MS = 45000;
// The backend stream is shared by every viewer, so each reset doubles the
// spacing to the next, up to this, until the stream plays again for a while.
// One viewer with a bad network then can't keep restarting it for the others.
const STREAM_BACKEND_RESET_MAX_SPACING_MS = 900000;
// After the app/page resumes, the previous WebRTC session is usually dead.
// Give the existing player a short window to prove it is alive, then reload
// immediately instead of waiting out the full stall/startup budgets.
const STREAM_RESUME_PROBE_TICKS = 3;
const STREAM_RESUME_PROBE_WINDOW_MS = 6000;
// Re-arm the resume probe after this long, so back-to-back app reopens each
// get a fast verdict. Reload churn stays capped by the reload budget below.
const STREAM_RESUME_PROBE_COOLDOWN_MS = 10000;
const STREAM_VISUAL_READY_SELECTORS = "video, img, canvas, ha-hls-player, ha-web-rtc-player";
// Hide the loader quickly when HA has mounted a stream/player element, while
// the stricter liveness watchdog continues in the background for self-healing.
const STREAM_LOADED_FAILOPEN_MS = 3500;
// On the local stream, the loader stays up (no fail-open) until there's a
// picture, for at most this long in total. A refused local start takes about
// 5 s and makes HA's player show an error just before the integration falls
// back and the card remounts on the cloud stream. Timed from the first blank
// tick on the route while the loader is still up, so remounts don't extend it. A stream still blank after
// this shows the player as before.
const STREAM_LOCAL_START_HOLD_MS = 20000;

export class NanitCard extends LitElement {
  @property({ attribute: false }) hass!: HomeAssistant;
  @state() private _config!: NanitCardConfig;
  @state() private _streamLoaded = false;
  private _streamHealthy = false;

  @state() private _showNetwork = false;
  @state() private _streamEpoch = 0;
  private _streamWatchdog?: ReturnType<typeof setInterval>;
  private _lastVideoTime = 0;
  private _sawProgress = false;
  private _stallStrikes = 0;
  private _startupStrikes = 0;
  private _healthyTicks = 0;
  private _reloadCount = 0;
  private _reloadWindowStart = 0;
  private _cooldownUntil = 0;
  private _streamMountedAt = 0;
  private _watchedEpoch = -1;
  private _recoveringStream = false;
  private _resumeRecoverUntil = 0;
  private _resumeProbeUntil = 0;
  private _backendRecoveryFallback: number | undefined;
  private _backendRecoveryInFlight = false;
  private _lastBackendResetAt = 0;
  // Backend resets since the stream last played for a while.
  private _backendResetStreak = 0;
  // The current mount decoded a frame (fail-open alone doesn't count).
  private _sawFrame = false;
  // The camera entity's stream_route on the last tick.
  private _lastRoute?: string;
  // When the local-start hold began (0: not running). Reset by a route
  // change, a picture, or the camera turning off.
  private _localHoldStartedAt = 0;
  // False while the stream area is scrolled out of view.
  private _inView = true;
  private _viewObserver?: IntersectionObserver;
  private _viewTarget?: Element;
  // The button-role element Space went down on, clicked on its keyup.
  private _spaceDownOn?: EventTarget | null;

  static styles = cardStyles;

  static getConfigElement() {
    return document.createElement("nanit-card-editor");
  }

  static getStubConfig(hass: HomeAssistant) {
    const cameraEntity = Object.keys(hass.states).find(
      (e) => e.startsWith("camera.") && hass.entities[e]?.platform === "nanit",
    );
    return { type: "custom:nanit-card", camera_entity_id: cameraEntity || "" };
  }

  setConfig(config: NanitCardConfig): void {
    if (!config) throw new Error("Invalid configuration");
    this._config = config;
  }

  getCardSize(): number {
    return 5;
  }

  private _entities(): NanitEntities {
    if (!this._config?.camera_entity_id || !this.hass) return {};
    return resolveEntities(this.hass, this._config.camera_entity_id);
  }

  private _isCameraOn(entities: NanitEntities): boolean {
    // Read-only mode has no power switch, only the camera power sensor.
    const power = entities.power ?? entities.power_state;
    if (!power) return true;
    // Unknown/unavailable control state is not an intentional power-off.
    // Keep the stream mounted so a reconnect can recover it; only an explicit
    // `off` state should collapse the card and show "Camera Off".
    return this.hass.states[power]?.state !== "off";
  }

  // "local" or "cloud": which stream a new view gets, set by the integration.
  private _streamRoute(entities: NanitEntities): string | undefined {
    if (!entities.camera) return undefined;
    const route = this.hass.states[entities.camera]?.attributes.stream_route;
    return typeof route === "string" ? route : undefined;
  }

  private _fireMoreInfo(entityId: string): void {
    this.dispatchEvent(
      new CustomEvent("hass-more-info", {
        bubbles: true,
        composed: true,
        detail: { entityId },
      }),
    );
  }

  private _toggleService(domain: string, service: string, entityId: string): void {
    this.hass.callService(domain, service, { entity_id: entityId });
  }

  // A div with the button role acts as a native button: Enter clicks on
  // keydown, Space on keyup after a keydown on the same element.
  private _onButtonKey(ev: KeyboardEvent, action: () => void): void {
    if (ev.key !== "Enter" && ev.key !== " ") return;
    if (ev.altKey || ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
    ev.preventDefault();
    if (ev.repeat) return;
    if (ev.key === "Enter") {
      if (ev.type === "keydown") action();
    } else if (ev.type === "keydown") {
      this._spaceDownOn = ev.currentTarget;
    } else if (this._spaceDownOn === ev.currentTarget) {
      this._spaceDownOn = undefined;
      action();
    }
  }

  private _onCardKeyDown = (ev: KeyboardEvent): void => {
    if (ev.key !== "Escape" || !this._showNetwork) return;
    // Inside a dialog (the card editor preview) Escape would close it too:
    // a modal <dialog> closes on any Escape that isn't default-prevented.
    ev.preventDefault();
    ev.stopPropagation();
    this._showNetwork = false;
    this.renderRoot.querySelector<HTMLElement>(".wifi-btn")?.focus();
  };

  // Tabbing out of the network popup closes it, as a click outside does.
  private _onNetworkFocusOut = (ev: FocusEvent): void => {
    const next = ev.relatedTarget as Node | null;
    if (next && !(ev.currentTarget as HTMLElement).contains(next)) this._showNetwork = false;
  };

  connectedCallback(): void {
    super.connectedCallback();
    document.addEventListener("visibilitychange", this._recoverStreamOnResume);
    window.addEventListener("pageshow", this._recoverStreamOnResume);
    // A card attached again restarts its watchdog in updated(), and
    // shouldUpdate() may skip the next hass.
    if (this.hasUpdated) this.requestUpdate();
  }

  disconnectedCallback(): void {
    super.disconnectedCallback();
    document.removeEventListener("visibilitychange", this._recoverStreamOnResume);
    window.removeEventListener("pageshow", this._recoverStreamOnResume);
    this._viewObserver?.disconnect();
    this._viewObserver = undefined;
    this._viewTarget = undefined;
    this._inView = true;
    this._clearStreamWatchdog();
    this._clearBackendRecoveryFallback();
  }

  // Only the hass changes that touch this card's entities re-render it.
  protected shouldUpdate(changedProps: PropertyValues): boolean {
    if (!changedProps.has("hass") || changedProps.size > 1) return true;
    const oldHass = changedProps.get("hass") as HomeAssistant | undefined;
    if (!oldHass || !this._config || oldHass.entities !== this.hass.entities) return true;
    const entityIds = [
      ...Object.values(this._entities()),
      this._config.temperature_entity_id,
      this._config.humidity_entity_id,
    ];
    return entityIds.some((eid) => eid && oldHass.states[eid] !== this.hass.states[eid]);
  }

  protected updated(changedProps: Map<string, unknown>): void {
    super.updated(changedProps);
    if (changedProps.has("_showNetwork") && this._showNetwork) {
      this.renderRoot.querySelector<HTMLElement>(".network-popup")?.focus({ preventScroll: true });
    }
    this._observeStreamView();
    const streamEl = this.renderRoot.querySelector("ha-camera-stream");
    if (streamEl) {
      // A new <ha-camera-stream> mounted (first render or a reload) — restart the
      // fail-open grace window for it.
      if (this._watchedEpoch !== this._streamEpoch) {
        this._watchedEpoch = this._streamEpoch;
        this._streamMountedAt = Date.now();
      }
      if (!this._streamWatchdog) this._startStreamWatchdog();
    } else {
      this._clearStreamWatchdog();
    }
  }

  private _startStreamWatchdog(): void {
    this._streamWatchdog = setInterval(() => this._checkStreamLiveness(), STREAM_WATCHDOG_INTERVAL_MS);
    this._checkStreamLiveness();
  }

  private _clearStreamWatchdog(): void {
    if (this._streamWatchdog) {
      clearInterval(this._streamWatchdog);
      this._streamWatchdog = undefined;
    }
  }

  private _hasVisualStreamElement(streamEl: Element): boolean {
    const root = streamEl.shadowRoot;
    if (!root) return false;
    if (root.querySelector(STREAM_VISUAL_READY_SELECTORS)) return true;

    for (const child of Array.from(root.querySelectorAll("*"))) {
      if ((child as HTMLElement).shadowRoot?.querySelector(STREAM_VISUAL_READY_SELECTORS)) return true;
    }

    return false;
  }

  private _findStreamVideo(streamEl: Element): HTMLVideoElement | null {
    const root = streamEl.shadowRoot;
    if (!root) return null;

    const direct = root.querySelector("video");
    if (direct) return direct as HTMLVideoElement;

    const player = root.querySelector("ha-hls-player, ha-web-rtc-player") as HTMLElement | null;
    const known = player?.shadowRoot?.querySelector("video");
    if (known) return known as HTMLVideoElement;

    for (const child of Array.from(root.querySelectorAll("*"))) {
      const video = (child as HTMLElement).shadowRoot?.querySelector("video");
      if (video) return video as HTMLVideoElement;
    }

    return null;
  }

  // During the post-resume probe window a dead player gets a fast verdict;
  // outside it, the normal (patient) budgets apply.
  private _strikeThreshold(base: number): number {
    return Date.now() < this._resumeProbeUntil
      ? Math.min(base, STREAM_RESUME_PROBE_TICKS)
      : base;
  }

  // A hidden page or a card out of view may have its player paused by the
  // browser, which is not a stall.
  private _isOutOfView(): boolean {
    return document.hidden || !this._inView;
  }

  // The stream area is a new element each time the camera turns on.
  private _observeStreamView(): void {
    const target = this.renderRoot.querySelector(".stream-wrap") ?? undefined;
    if (target === this._viewTarget || typeof IntersectionObserver === "undefined") return;
    this._viewObserver ??= new IntersectionObserver(this._onViewChange);
    if (this._viewTarget) this._viewObserver.unobserve(this._viewTarget);
    this._viewTarget = target;
    this._inView = true;
    if (target) this._viewObserver.observe(target);
  }

  private _onViewChange = (entries: IntersectionObserverEntry[]): void => {
    const entry = entries.filter((e) => e.target === this._viewTarget).pop();
    if (!entry) return;
    const wasInView = this._inView;
    this._inView = entry.isIntersecting;
    // Back in view: a player the browser paused gets play() and the fast
    // probe, as on a return to the tab.
    if (this._inView && !wasInView) this._recoverStreamOnResume();
  };

  private _checkStreamLiveness(): void {
    const streamEl = this.renderRoot.querySelector("ha-camera-stream");
    if (!streamEl) return;

    // Remounting or resetting a stream nobody here watches would only churn
    // it for other viewers. Checks start again from zero once it is back.
    if (this._isOutOfView()) {
      this._stallStrikes = 0;
      this._startupStrikes = 0;
      return;
    }

    const hasVisualStream = this._hasVisualStreamElement(streamEl);
    const video = this._findStreamVideo(streamEl);

    if (video && video.readyState >= 2) {
      this._sawFrame = true;
      this._localHoldStartedAt = 0;
    }

    // The integration fell back from the local stream to the cloud one. A
    // player that opened the local stream has nothing to play and won't ask
    // again, so remount now rather than waiting out the startup budget. A
    // player showing a picture is left alone.
    // An unavailable camera entity (the relay reconnecting) carries no
    // stream_route, so only a defined route is remembered and a flip across
    // that gap is still seen.
    const route = this._streamRoute(this._entities());
    const fellBack = this._lastRoute === "local" && route === "cloud";
    // The other way round the running stream has just been moved to the local
    // URL, which is publishing. A player on the old stream only notices once
    // it stalls, so it is remounted now, picture or not.
    const movedLocal = this._lastRoute === "cloud" && route === "local";
    if (route !== undefined) {
      if (route !== this._lastRoute) this._localHoldStartedAt = 0;
      this._lastRoute = route;
    }
    if ((fellBack && !this._sawFrame) || movedLocal) {
      // Skips the reload backoff: this remount is caused by the route change,
      // not by a stall, and route changes are spaced by the cooldown. A reset
      // still pending from a stall on the old route would hit the new stream
      // while it warms up.
      this._clearBackendRecoveryFallback();
      this._cooldownUntil = 0;
      this._reloadStream(false);
      return;
    }

    let holdLoader = false;
    if (!this._sawFrame && route === "local" && this._streamMountedAt > 0) {
      // Only started while the loader is still up, so it can't run out
      // behind a player that already failed open.
      if (this._localHoldStartedAt === 0 && !this._streamLoaded) {
        this._localHoldStartedAt = Date.now();
      }
      holdLoader =
        this._localHoldStartedAt !== 0 &&
        Date.now() - this._localHoldStartedAt < STREAM_LOCAL_START_HOLD_MS;
    }

    // Fail open: after a grace window, hide the loader unless the local-start
    // hold is running. Never let it permanently cover a stream that is
    // actually playing (e.g. WebRTC, where currentTime is unreliable, or when
    // the <video> can't be located).
    if (
      !holdLoader &&
      !this._streamLoaded &&
      this._streamMountedAt > 0 &&
      Date.now() - this._streamMountedAt > STREAM_LOADED_FAILOPEN_MS
      && hasVisualStream
    ) {
      this._streamLoaded = true;
    }

    if (!video) {
      this._startupStrikes += 1;
      const threshold = hasVisualStream
        ? STREAM_VISUAL_STARTUP_RELOAD_TICKS
        : STREAM_STARTUP_RELOAD_TICKS;
      if (this._startupStrikes >= this._strikeThreshold(threshold)) void this._recoverStream();
      return;
    }

    // A decoded frame is available (readyState >= HAVE_CURRENT_DATA). This is the
    // robust "there is a picture to show" signal for both HLS and WebRTC, where
    // currentTime may never advance — so hide the loader immediately.
    if (!this._streamLoaded && video.readyState >= 2) {
      this._streamLoaded = true;
    }

    if (video.readyState < 2) {
      this._startupStrikes += 1;
      if (this._startupStrikes >= this._strikeThreshold(STREAM_STARTUP_RELOAD_TICKS)) {
        void this._recoverStream();
      }
      return;
    }

    if (video.currentTime > this._lastVideoTime + STREAM_PROGRESS_EPSILON) {
      this._lastVideoTime = video.currentTime;
      this._sawProgress = true;
      this._stallStrikes = 0;
      this._startupStrikes = 0;
      this._streamLoaded = true;
      this._streamHealthy = true;
      this._clearBackendRecoveryFallback();
      // Refill the reload budget only after *sustained* playback, so a feed
      // that flaps (one frame, then freeze) can't keep topping it up.
      if (!video.paused && ++this._healthyTicks >= STREAM_HEALTHY_RESET_TICKS) {
        this._reloadCount = 0;
        this._cooldownUntil = 0;
        this._reloadWindowStart = 0;
        this._backendResetStreak = 0;
      }
      return;
    }

    this._healthyTicks = 0;
    this._streamHealthy = false;

    if (!this._sawProgress) {
      this._startupStrikes += 1;
      if (this._startupStrikes >= this._strikeThreshold(STREAM_STARTUP_RELOAD_TICKS)) {
        void this._recoverStream();
      }
      return;
    }

    this._stallStrikes += 1;
    if (this._stallStrikes >= this._strikeThreshold(STREAM_STALL_TICKS)) void this._recoverStream();
  }

  private _requestBackendStreamReset(): Promise<void> {
    const entities = this._entities();
    if (!entities.camera) return Promise.resolve();
    return this.hass.callService("nanit", "reset_stream", {
      entity_id: entities.camera,
      skip_if_recent: true,
    });
  }

  private _clearBackendRecoveryFallback(): void {
    if (this._backendRecoveryFallback !== undefined) {
      window.clearTimeout(this._backendRecoveryFallback);
      this._backendRecoveryFallback = undefined;
    }
  }

  // 45 s before the second reset, then twice as long before each next one.
  private _backendResetSpacing(): number {
    const doublings = Math.max(0, this._backendResetStreak - 1);
    return Math.min(
      STREAM_BACKEND_RESET_MIN_SPACING_MS * 2 ** doublings,
      STREAM_BACKEND_RESET_MAX_SPACING_MS,
    );
  }

  private _scheduleBackendRecoveryFallback(): void {
    // Recoveries come faster than the fallback, so a pending one is kept
    // rather than pushed back, or it would never fire.
    if (this._backendRecoveryFallback !== undefined) return;
    this._backendRecoveryFallback = window.setTimeout(() => {
      this._backendRecoveryFallback = undefined;
      if (this._streamHealthy || this._backendRecoveryInFlight || this._isOutOfView()) return;
      const now = Date.now();
      if (now - this._lastBackendResetAt < this._backendResetSpacing()) {
        // The backend was reset moments ago — its replacement stream may
        // still be warming up. Restart only the viewer; another backend
        // reset here would destroy the warmup and loop forever.
        this._reloadStream();
        return;
      }
      this._lastBackendResetAt = now;
      this._backendResetStreak += 1;
      this._backendRecoveryInFlight = true;
      void this._requestBackendStreamReset()
        .catch(() => undefined)
        .finally(() => {
          this._backendRecoveryInFlight = false;
          // The old player's stream is gone now, so remount even during the
          // reload backoff, and keep the backoff for the stalls after it.
          const cooldownUntil = this._cooldownUntil;
          this._cooldownUntil = 0;
          this._reloadStream(false);
          this._cooldownUntil = cooldownUntil;
        });
    }, STREAM_BACKEND_RESET_FALLBACK_MS);
  }

  private async _recoverStream(): Promise<void> {
    if (this._recoveringStream) return;
    this._recoveringStream = true;
    try {
      // First restart only the viewer. HA/go2rtc may still be warming up and
      // resetting the backend cache here can turn a slow startup into a loop.
      this._reloadStream();
      this._scheduleBackendRecoveryFallback();
    } finally {
      this._recoveringStream = false;
    }
  }

  private _recoverStreamOnResume = (): void => {
    if (this._isOutOfView()) return;
    const entities = this._entities();
    if (!this._isCameraOn(entities)) return;
    const streamEl = this.renderRoot.querySelector("ha-camera-stream");
    if (!streamEl) return;

    // A suspended tab often just pauses the <video>; resuming it in place is
    // instant, while a remount takes seconds. Safe no-op when already playing.
    const video = this._findStreamVideo(streamEl);
    if (video?.paused) void video.play().catch(() => undefined);

    const now = Date.now();
    if (now < this._resumeRecoverUntil) return;
    this._resumeRecoverUntil = now + STREAM_RESUME_PROBE_COOLDOWN_MS;
    this._startupStrikes = 0;
    this._stallStrikes = 0;
    this._healthyTicks = 0;
    // Judge progress from the current position — pre-suspend history must not
    // count for or against the probe verdict.
    if (video) this._lastVideoTime = video.currentTime;
    this._resumeProbeUntil = now + STREAM_RESUME_PROBE_WINDOW_MS;
    this._checkStreamLiveness();
  };

  // countReload=false is a deliberate remount after a fallback, which must not
  // use up the budget a real stall right after it needs.
  private _reloadStream(countReload = true): void {
    const now = Date.now();
    // Backing off after hitting the cap — don't remount.
    if (now < this._cooldownUntil) {
      this._stallStrikes = 0;
      this._startupStrikes = 0;
      return;
    }
    // Start a fresh window once the previous one has fully elapsed.
    if (now - this._reloadWindowStart > STREAM_RELOAD_COOLDOWN_MS) {
      this._reloadWindowStart = now;
      this._reloadCount = 0;
    }

    if (countReload) {
      this._reloadCount += 1;
      if (this._reloadCount >= STREAM_MAX_RELOADS) {
        this._cooldownUntil = now + STREAM_RELOAD_COOLDOWN_MS;
      }
    }

    this._streamEpoch += 1;
    this._streamLoaded = false;
    this._sawFrame = false;
    this._streamHealthy = false;
    this._lastVideoTime = 0;
    this._sawProgress = false;
    this._stallStrikes = 0;
    this._startupStrikes = 0;
    this._healthyTicks = 0;
    // The fresh player warms up under the normal startup budget — the fast
    // probe only accelerates the verdict on the pre-resume player.
    this._resumeProbeUntil = 0;
  }


  private _resetStreamState(): void {
    this._streamLoaded = false;
    this._streamHealthy = false;
    this._clearStreamWatchdog();
    this._clearBackendRecoveryFallback();
    this._lastVideoTime = 0;
    this._sawProgress = false;
    this._stallStrikes = 0;
    this._startupStrikes = 0;
    this._healthyTicks = 0;
    this._reloadWindowStart = 0;
    this._resumeRecoverUntil = 0;
    this._resumeProbeUntil = 0;
    this._streamMountedAt = 0;
    this._watchedEpoch = -1;
    this._sawFrame = false;
    this._lastRoute = undefined;
    this._localHoldStartedAt = 0;
  }

  protected render(): TemplateResult {
    if (!this.hass || !this._config) {
      return html`<ha-card><div class="header"><span class="device-name">Nanit</span></div></ha-card>`;
    }

    const entities = this._entities();
    const cameraOn = this._isCameraOn(entities);
    if (!cameraOn) {
      this._resetStreamState();
    }
    const deviceName = entities.camera
      ? getDeviceName(this.hass, entities.camera)
      : "Nanit";

    return html`
      <ha-card @keydown=${this._onCardKeyDown}>
        ${this._renderHeader(deviceName, entities, cameraOn)}
        <div class="card-content ${cameraOn ? "" : "collapsed"}">
          ${cameraOn ? this._renderStream(entities) : nothing}
          ${cameraOn ? this._renderControls(entities) : nothing}
        </div>
      </ha-card>
    `;
  }

  private _renderHeader(
    deviceName: string,
    entities: NanitEntities,
    cameraOn: boolean,
  ): TemplateResult {
    const hasWifi = !this._config.hide_connectivity_status
      && (isEntityAvailable(this.hass, entities.wifi_ssid)
        || isEntityAvailable(this.hass, entities.wifi_signal)
        || isEntityAvailable(this.hass, entities.wifi_frequency));
    const showDeviceBadge = !this._config.hide_baby_name;
    const showPowerButton = entities.power && !this._config.hide_power_button;
    const showHeader = showDeviceBadge || !cameraOn || hasWifi || showPowerButton;

    if (!showHeader) return html``;

    return html`
      <div class="header">
        ${showDeviceBadge
          ? html`
              <div class="device-badge">
                <ha-icon icon="mdi:baby-face-outline"></ha-icon>
                <span class="device-name">${deviceName}</span>
              </div>
            `
          : nothing}
        ${!cameraOn
          ? html`<span class="camera-off-label">Camera Off</span>`
          : nothing}
        <div class="header-actions">
          ${hasWifi
            ? html`
                <button
                  class="wifi-btn"
                  aria-label="Network"
                  aria-haspopup="dialog"
                  aria-expanded=${this._showNetwork ? "true" : "false"}
                  @click=${() => { this._showNetwork = !this._showNetwork; }}
                >
                  <ha-icon icon="mdi:wifi"></ha-icon>
                </button>
              `
            : nothing}
          ${showPowerButton
            ? html`
                <button
                  class="power-btn ${cameraOn ? "" : "off"}"
                  aria-label="Camera power"
                  aria-pressed=${cameraOn ? "true" : "false"}
                  @click=${() => this._toggleService("switch", "toggle", entities.power!)}
                >
                  <ha-icon icon="mdi:power"></ha-icon>
                </button>
              `
            : nothing}
        </div>
      </div>
      ${this._showNetwork ? this._renderNetworkPopup(entities) : nothing}
    `;
  }

  private _renderNetworkPopup(entities: NanitEntities): TemplateResult {
    const ssid = entities.wifi_ssid ? this.hass.states[entities.wifi_ssid]?.state : undefined;
    const signal = entities.wifi_signal ? this.hass.states[entities.wifi_signal]?.state : undefined;
    const signalUnit = entities.wifi_signal
      ? (this.hass.states[entities.wifi_signal]?.attributes.unit_of_measurement as string) ?? "dBm"
      : "dBm";
    const freq = entities.wifi_frequency ? this.hass.states[entities.wifi_frequency]?.state : undefined;
    const freqUnit = entities.wifi_frequency
      ? (this.hass.states[entities.wifi_frequency]?.attributes.unit_of_measurement as string) ?? "MHz"
      : "MHz";

    const signalNum = signal ? parseInt(signal, 10) : -100;
    let signalLabel = "Weak";
    let signalColor = "#e74c3c";
    if (signalNum >= -50) { signalLabel = "Excellent"; signalColor = "#2ecc71"; }
    else if (signalNum >= -60) { signalLabel = "Good"; signalColor = "var(--nanit-teal)"; }
    else if (signalNum >= -70) { signalLabel = "Fair"; signalColor = "var(--nanit-amber)"; }

    return html`
      <div class="network-backdrop" @click=${() => { this._showNetwork = false; }}></div>
      <div
        class="network-popup"
        role="dialog"
        aria-label="Network"
        tabindex="-1"
        @focusout=${this._onNetworkFocusOut}
      >
        <div class="network-header">
          <ha-icon icon="mdi:wifi"></ha-icon>
          <span>Network</span>
        </div>
        ${ssid
          ? html`
              <div class="network-row">
                <ha-icon icon="mdi:router-wireless"></ha-icon>
                <div class="network-detail">
                  <span class="network-label">WiFi Name</span>
                  <span class="network-value">${ssid}</span>
                </div>
              </div>
            `
          : nothing}
        ${signal
          ? html`
              <div class="network-row">
                <ha-icon icon="mdi:signal" style="color: ${signalColor}"></ha-icon>
                <div class="network-detail">
                  <span class="network-label">Signal Strength</span>
                  <span class="network-value">${signal} ${signalUnit} · <span style="color: ${signalColor}">${signalLabel}</span></span>
                </div>
              </div>
            `
          : nothing}
        ${freq
          ? html`
              <div class="network-row">
                <ha-icon icon="mdi:frequency"></ha-icon>
                <div class="network-detail">
                  <span class="network-label">Frequency</span>
                  <span class="network-value">${freq} ${freqUnit}</span>
                </div>
              </div>
            `
          : nothing}
      </div>
    `;
  }

  private _renderStream(entities: NanitEntities): TemplateResult {
    const cameraState = entities.camera
      ? this.hass.states[entities.camera]
      : undefined;
    const openCamera = () => entities.camera && this._fireMoreInfo(entities.camera);

    return html`
      <div class="stream-wrap">
        ${cameraState
          ? html`
              <div
                class="stream-click"
                role="button"
                tabindex="0"
                aria-label="Camera details"
                @click=${openCamera}
                @keydown=${(ev: KeyboardEvent) => this._onButtonKey(ev, openCamera)}
                @keyup=${(ev: KeyboardEvent) => this._onButtonKey(ev, openCamera)}
              >
                ${keyed(`${entities.camera}-${this._streamEpoch}`, html`
                  <ha-camera-stream
                    muted
                    data-stream-epoch=${this._streamEpoch}
                    .hass=${this.hass}
                    .stateObj=${cameraState}

                  ></ha-camera-stream>
                `)}
              </div>
              <div class="stream-loader ${this._streamLoaded ? "hidden" : ""}">
                <div class="loader-content">
                  <ha-icon icon="mdi:camera"></ha-icon>
                  <div class="loader-spinner"></div>
                </div>
              </div>
            `
          : html`
              <div
                class="stream-placeholder"
                role="button"
                tabindex="0"
                aria-label="Camera details"
                @click=${openCamera}
                @keydown=${(ev: KeyboardEvent) => this._onButtonKey(ev, openCamera)}
                @keyup=${(ev: KeyboardEvent) => this._onButtonKey(ev, openCamera)}
              >
                <ha-icon icon="mdi:camera-off"></ha-icon>
              </div>
            `}
        ${this._renderSensorOverlays(entities)}
        ${this._renderDetectionOverlays(entities)}
      </div>
    `;
  }

  private _renderSensorOverlays(entities: NanitEntities): TemplateResult {
    const pills: TemplateResult[] = [];
    const temperatureEntity = this._config.temperature_entity_id || entities.temperature;
    const humidityEntity = this._config.humidity_entity_id || entities.humidity;

    if (isEntityAvailable(this.hass, temperatureEntity)) {
      const val = parseFloat(this.hass.states[temperatureEntity!].state);
      // No reading (unknown or unavailable) shows dashes, as the Nanit app does.
      const display = isNaN(val) ? "--" : val.toFixed(1);
      const unit = isNaN(val)
        ? ""
        : ((this.hass.states[temperatureEntity!].attributes.unit_of_measurement as string) ?? "");
      pills.push(this._renderPill(
        "pill-temp",
        `Temperature ${isNaN(val) ? "unknown" : `${display}${unit}`}`,
        temperatureEntity!,
        "mdi:thermometer",
        `${display}${unit}`,
      ));
    }

    if (isEntityAvailable(this.hass, humidityEntity)) {
      const val = parseFloat(this.hass.states[humidityEntity!].state);
      const display = isNaN(val) ? "--" : val.toFixed(1);
      const unit = isNaN(val)
        ? ""
        : ((this.hass.states[humidityEntity!].attributes.unit_of_measurement as string) ?? "%");
      pills.push(this._renderPill(
        "pill-humid",
        `Humidity ${isNaN(val) ? "unknown" : `${display}${unit}`}`,
        humidityEntity!,
        "mdi:water-percent",
        `${display}${unit}`,
      ));
    }

    if (pills.length === 0) return html``;
    return html`<div class="overlay-top">${pills}</div>`;
  }

  // A pill opens its entity's more-info dialog, by mouse or keyboard.
  private _renderPill(
    classes: string,
    label: string,
    entityId: string,
    icon: string,
    text: string,
  ): TemplateResult {
    const open = () => this._fireMoreInfo(entityId);
    return html`
      <div
        class="pill ${classes}"
        role="button"
        tabindex="0"
        aria-label=${label}
        @click=${open}
        @keydown=${(ev: KeyboardEvent) => this._onButtonKey(ev, open)}
        @keyup=${(ev: KeyboardEvent) => this._onButtonKey(ev, open)}
      >
        <ha-icon icon=${icon}></ha-icon>
        <span>${text}</span>
      </div>
    `;
  }

  private _renderDetectionOverlays(entities: NanitEntities): TemplateResult {
    const hasMotion = isEntityAvailable(this.hass, entities.motion);
    const hasSound = isEntityAvailable(this.hass, entities.sound);
    if (!hasMotion && !hasSound) return html``;

    const motionOn = hasMotion && this.hass.states[entities.motion!].state === "on";
    const soundOn = hasSound && this.hass.states[entities.sound!].state === "on";

    return html`
      <div class="overlay-bottom">
        ${hasMotion
          ? this._renderPill(
              motionOn ? "active motion-active" : "",
              motionOn ? "Motion detected" : "Motion clear",
              entities.motion!,
              "mdi:motion-sensor",
              motionOn ? "Motion" : "Clear",
            )
          : html`<div></div>`}
        ${hasSound
          ? this._renderPill(
              soundOn ? "active sound-active" : "",
              soundOn ? "Sound detected" : "Sound quiet",
              entities.sound!,
              "mdi:ear-hearing",
              soundOn ? "Sound" : "Quiet",
            )
          : nothing}
      </div>
    `;
  }

  private _renderControls(entities: NanitEntities): TemplateResult {
    const hasNightLight = !this._config.hide_night_light
      && isEntityAvailable(this.hass, entities.night_light);
    const hasSoundMachine = !this._config.hide_sound_machine
      && isEntityAvailable(this.hass, entities.sound_machine);
    if (!hasNightLight && !hasSoundMachine) return html``;

    return html`
      <div class="controls">
        ${hasNightLight ? this._renderNightLight(entities.night_light!) : nothing}
        ${hasSoundMachine ? this._renderSoundMachine(entities.sound_machine!) : nothing}
      </div>
    `;
  }

  // Dragging moves the fill and the value read out with the thumb.
  private _onSliderInput = (ev: Event): void => {
    const input = ev.target as HTMLInputElement;
    const slider = input.closest(".nanit-slider") as HTMLElement | null;
    if (slider) slider.style.setProperty("--slider-pct", `${input.value}%`);
    input.setAttribute("aria-valuetext", `${input.value}%`);
  };

  private _renderNightLight(entityId: string): TemplateResult {
    const state = this.hass.states[entityId];
    const isOn = state?.state === "on";
    const brightness = (state?.attributes.brightness as number) ?? 0;
    const brightnessPercent = Math.round((brightness / 255) * 100);

    return html`
      <div class="control-section control-section-light">
        <span class="control-label">Night Light</span>
        <div class="control-row">
          <button
            class="icon-btn ${isOn ? "active" : ""}"
            aria-label="Night light"
            aria-pressed=${isOn ? "true" : "false"}
            @click=${() => this._toggleService("light", "toggle", entityId)}
          >
            <ha-icon icon="mdi:lightbulb${isOn ? "" : "-outline"}"></ha-icon>
          </button>
          <div class="slider-row">
            <div class="nanit-slider" style="--slider-pct: ${brightnessPercent}%">
              <input
                type="range"
                min="0"
                max="100"
                aria-label="Night light brightness"
                aria-valuetext="${brightnessPercent}%"
                .value=${String(brightnessPercent)}
                @input=${this._onSliderInput}
                @change=${(ev: Event) => {
                  const val = Number((ev.target as HTMLInputElement).value);
                  if (val === 0) {
                    this.hass.callService("light", "turn_off", {
                      entity_id: entityId,
                    });
                  } else {
                    this.hass.callService("light", "turn_on", {
                      entity_id: entityId,
                      brightness: Math.round((val / 100) * 255),
                    });
                  }
                }}
              />
            </div>
          </div>
        </div>
      </div>
    `;
  }

  private _renderSoundMachine(entityId: string): TemplateResult {
    const state = this.hass.states[entityId];
    const isPlaying = state?.state === "playing";
    const currentSource = (state?.attributes.source as string) ?? "";
    const sourceList = (state?.attributes.source_list as string[]) ?? [];
    const volume = (state?.attributes.volume_level as number) ?? 0;
    const volumePercent = Math.round(volume * 100);

    return html`
      <div class="control-section control-section-sound">
        <div class="section-header">
          <span class="control-label">Sound Machine</span>
          ${sourceList.length > 0
            ? html`
                <div class="source-list">
                  ${sourceList.map(
                    (source) => html`
                      <button
                        class="source-icon ${source === currentSource ? "active" : ""}"
                        title=${this._formatSourceName(source)}
                        aria-pressed=${source === currentSource ? "true" : "false"}
                        @click=${() =>
                          this.hass.callService("media_player", "select_source", {
                            entity_id: entityId,
                            source,
                          })}
                      >
                        <ha-icon icon=${this._sourceIcon(source)}></ha-icon>
                      </button>
                    `,
                  )}
                </div>
              `
            : nothing}
        </div>
        <div class="control-row">
          <button
            class="icon-btn ${isPlaying ? "active" : ""}"
            aria-label="Sound machine"
            aria-pressed=${isPlaying ? "true" : "false"}
            @click=${() =>
              this._toggleService(
                "media_player",
                isPlaying ? "media_stop" : "media_play",
                entityId,
              )}
          >
            <ha-icon icon="mdi:${isPlaying ? "stop" : "play"}"></ha-icon>
          </button>
          ${isPlaying
            ? html`<span class="track-name">${this._formatSourceName(currentSource)}</span>`
            : nothing}
          <div class="slider-row">
            <div class="nanit-slider" style="--slider-pct: ${volumePercent}%">
              <input
                type="range"
                min="0"
                max="100"
                aria-label="Sound machine volume"
                aria-valuetext="${volumePercent}%"
                .value=${String(volumePercent)}
                @input=${this._onSliderInput}
                @change=${(ev: Event) => {
                  const val = Number((ev.target as HTMLInputElement).value);
                  this.hass.callService("media_player", "volume_set", {
                    entity_id: entityId,
                    volume_level: val / 100,
                  });
                }}
              />
            </div>
          </div>
        </div>
      </div>
    `;
  }

  private _sourceIcon(source: string): string {
    const key = source.replace(/\.wav$/i, "").toLowerCase();
    const icons: Record<string, string> = {
      white_noise: "mdi:sine-wave",
      birds: "mdi:bird",
      waves: "mdi:waves",
      wind: "mdi:weather-windy",
      rain: "mdi:weather-rainy",
      water_stream: "mdi:water",
      fan: "mdi:fan",
      heartbeat: "mdi:heart-pulse",
      dryer: "mdi:tumble-dryer",
      vacuum: "mdi:robot-vacuum",
    };
    return icons[key] ?? "mdi:music-note";
  }

  private _formatSourceName(source: string): string {
    return source.replace(/\.wav$/i, "").replace(/_/g, " ");
  }
}

declare global {
  interface HTMLElementTagNameMap {
    "nanit-card": NanitCard;
  }
  interface Window {
    customCards?: Array<{
      type: string;
      name: string;
      description: string;
      preview: boolean;
    }>;
  }
}

// Another copy of the bundle (an old resource URL) may have loaded already.
if (customElements.get("nanit-card")) {
  console.info("nanit-card: another copy of the card loaded first, check the dashboard resources");
} else {
  customElements.define("nanit-card", NanitCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === "nanit-card")) {
  window.customCards.push({
    type: "nanit-card",
    name: "Nanit Camera",
    description: "Camera stream with controls for Nanit baby cameras",
    preview: true,
  });
}

// Runs the built card in happy-dom with a fake clock and fake Home Assistant
// elements. Each test file runs in its own process, so it gets its own DOM.
import { GlobalRegistrator } from "@happy-dom/global-registrator";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const realSetImmediate = globalThis.setImmediate;

GlobalRegistrator.register({ url: "http://localhost:8123/" });

const here = path.dirname(fileURLToPath(import.meta.url));
// The bundle Home Assistant loads. NANIT_CARD_BUNDLE points the tests at
// another build, such as the scratch build `just verify` makes.
export const BUNDLE = path.resolve(
  process.env.NANIT_CARD_BUNDLE ?? path.join(here, "../../custom_components/nanit/frontend/nanit-card.js"),
);

// ─── Fake clock ──────────────────────────────────────────────────────────
// Every timer and Date.now() run on it, so minutes of watchdog ticks take
// milliseconds and land on exact times.

export const clock = { start: 1_700_000_000_000, now: 1_700_000_000_000 };
const timers = new Map();
let nextTimerId = 1;
const advanceHooks = [];

function schedule(fn, ms, args, repeat) {
  const delay = Math.max(0, Number(ms) || 0);
  const id = nextTimerId++;
  timers.set(id, { at: clock.now + delay, fn, args, every: repeat ? Math.max(1, delay) : 0 });
  return id;
}

globalThis.setTimeout = (fn, ms, ...args) => schedule(fn, ms, args, false);
globalThis.setInterval = (fn, ms, ...args) => schedule(fn, ms, args, true);
globalThis.clearTimeout = (id) => void timers.delete(id);
globalThis.clearInterval = (id) => void timers.delete(id);
Date.now = () => clock.now;

/** Seconds since the test started on the fake clock. */
export const elapsed = () => (clock.now - clock.start) / 1000;

/** Lets promises and Lit updates settle without moving the clock. */
export async function flush() {
  for (let i = 0; i < 3; i++) await new Promise((resolve) => realSetImmediate(resolve));
}

function moveClockTo(at) {
  const dt = at - clock.now;
  clock.now = at;
  if (dt > 0) for (const hook of advanceHooks) hook(dt);
}

/** Moves the clock forward, firing every timer that falls due on the way. */
export async function advance(ms) {
  const target = clock.now + ms;
  for (;;) {
    let due;
    for (const [id, timer] of timers) {
      if (timer.at <= target && (!due || timer.at < due[1].at)) due = [id, timer];
    }
    if (!due) break;
    const [id, timer] = due;
    moveClockTo(Math.max(clock.now, timer.at));
    if (timer.every) timer.at += timer.every;
    else timers.delete(id);
    timer.fn(...timer.args);
    await flush();
  }
  moveClockTo(target);
  await flush();
}

export const advanceSeconds = (seconds) => advance(seconds * 1000);

/** Advances one second at a time until check() is true, or fails after maxSeconds. */
export async function advanceUntil(check, maxSeconds, what = "condition") {
  for (let i = 0; i < maxSeconds; i++) {
    if (check()) return elapsed();
    await advanceSeconds(1);
  }
  if (check()) return elapsed();
  throw new Error(`${what} not met within ${maxSeconds} s`);
}

// ─── Page visibility and intersection ─────────────────────────────────

let pageHidden = false;
Object.defineProperty(document, "hidden", { configurable: true, get: () => pageHidden });
Object.defineProperty(document, "visibilityState", {
  configurable: true,
  get: () => (pageHidden ? "hidden" : "visible"),
});

export async function setPageHidden(hidden) {
  pageHidden = hidden;
  document.dispatchEvent(new Event("visibilitychange"));
  await flush();
}

const observers = new Set();
// happy-dom's IntersectionObserver never calls back, so the tests decide.
globalThis.IntersectionObserver = class {
  constructor(callback) {
    this.callback = callback;
    this.targets = new Set();
    observers.add(this);
  }
  observe(target) {
    this.targets.add(target);
  }
  unobserve(target) {
    this.targets.delete(target);
  }
  disconnect() {
    this.targets.clear();
    observers.delete(this);
  }
  takeRecords() {
    return [];
  }
};

/** Reports every observed element as scrolled into or out of view. */
export async function setInView(isIntersecting) {
  for (const observer of [...observers]) {
    const entries = [...observer.targets].map((target) => ({ target, isIntersecting }));
    if (entries.length) observer.callback(entries, observer);
  }
  await flush();
}

// ─── Fake player ──────────────────────────────────────────────────────
// Every <ha-camera-stream> the card mounts gets a <video> that reads this.

export const media = {
  readyState: 4,
  currentTime: 0,
  paused: false,
  // Whether currentTime moves with the clock while not paused.
  progressing: true,
  // Whether play() on a paused video starts it again.
  resumable: true,
  // Where the <video> sits: "video" in the stream's shadow root, "nested"
  // inside an ha-web-rtc-player in it, "img" for a still-image player with
  // no <video>, or "none" for an empty player.
  element: "video",
  plays: 0,
};

advanceHooks.push((dt) => {
  if (media.progressing && !media.paused && media.readyState >= 2) media.currentTime += dt / 1000;
});

/** A stream that plays: frames decoded, time moving. */
export function playing() {
  Object.assign(media, { readyState: 4, paused: false, progressing: true, resumable: true });
}

/** A player that never gets a frame. */
export function neverStarts() {
  Object.assign(media, { readyState: 0, currentTime: 0, paused: false, progressing: false });
}

/** A player that shows a frame and stops moving, as a dead backend does. */
export function frozen() {
  Object.assign(media, { readyState: 4, progressing: false });
}

export const streams = { mounted: 0 };

const seenStreams = new WeakSet();

class FakeCameraStream extends HTMLElement {
  constructor() {
    super();
    const root = this.attachShadow({ mode: "open" });
    if (media.element === "img") root.appendChild(document.createElement("img"));
    if (media.element !== "video" && media.element !== "nested") return;
    const video = document.createElement("video");
    Object.defineProperty(video, "readyState", { get: () => media.readyState });
    Object.defineProperty(video, "currentTime", { get: () => media.currentTime });
    Object.defineProperty(video, "paused", { get: () => media.paused });
    video.play = () => {
      media.plays += 1;
      if (media.resumable) media.paused = false;
      return Promise.resolve();
    };
    if (media.element === "video") {
      root.appendChild(video);
    } else {
      const player = document.createElement("ha-web-rtc-player");
      player.attachShadow({ mode: "open" }).appendChild(video);
      root.appendChild(player);
    }
  }

  // Counted when attached: a copy in a template is built but never attached.
  connectedCallback() {
    if (seenStreams.has(this)) return;
    seenStreams.add(this);
    streams.mounted += 1;
  }
}

class FakeSwitch extends HTMLElement {
  checked = false;
}

customElements.define("ha-camera-stream", FakeCameraStream);
customElements.define("ha-switch", FakeSwitch);
for (const tag of ["ha-card", "ha-icon", "ha-entity-picker"]) {
  customElements.define(tag, class extends HTMLElement {});
}

export const cardModule = await import(pathToFileURL(BUNDLE).href);

/** Loads the bundle again as a separate module, as a second dashboard resource does. */
export const loadBundleAgain = () => import(`${pathToFileURL(BUNDLE).href}?copy=${nextTimerId++}`);

// ─── Home Assistant ───────────────────────────────────────────────────

const CAMERA = "camera.nursery_camera";

/**
 * Entities of one Nanit camera device, as the integration registers them.
 * Each entry: [entity_id, state, attributes, registry fields].
 */
export function nanitDevice({ device = "d1", prefix = "nursery", power = "on", readOnly = false } = {}) {
  const nanit = (translation_key, extra = {}) => ({ device_id: device, platform: "nanit", translation_key, ...extra });
  const entries = [
    [`camera.${prefix}_camera`, "streaming", { friendly_name: "Nursery Camera", stream_route: "cloud" }, nanit(null)],
    [`sensor.${prefix}_temperature`, "21.46", { device_class: "temperature", unit_of_measurement: "°C" }, nanit("temperature")],
    [`sensor.${prefix}_humidity`, "48.2", { device_class: "humidity", unit_of_measurement: "%" }, nanit("humidity")],
    [`binary_sensor.${prefix}_motion`, "off", { device_class: "motion" }, nanit("motion")],
    [`binary_sensor.${prefix}_sound`, "off", { device_class: "sound" }, nanit("sound")],
    [`light.${prefix}_night_light`, "on", { brightness: 128 }, nanit("night_light")],
    [
      `media_player.${prefix}_sound_machine`,
      "idle",
      { source: "white_noise.wav", source_list: ["white_noise.wav", "birds.wav"], volume_level: 0.3 },
      nanit("sound_machine"),
    ],
    [`sensor.${prefix}_wifi_ssid`, "Nursery WiFi", {}, nanit("wifi_ssid", { entity_category: "diagnostic" })],
    [
      `sensor.${prefix}_wifi_signal`,
      "-55",
      { device_class: "signal_strength", unit_of_measurement: "dBm" },
      nanit("wifi_signal", { entity_category: "diagnostic" }),
    ],
  ];
  if (readOnly) {
    entries.push([`binary_sensor.${prefix}_camera_power`, power, { device_class: "power" }, nanit("camera_power")]);
  } else {
    entries.push([`switch.${prefix}_camera_power`, power, {}, nanit("camera_power")]);
  }
  return entries;
}

/** A hass object that records service calls. */
export function makeHass(entries = nanitDevice()) {
  const states = {};
  const entities = {};
  for (const [entity_id, state, attributes = {}, registry] of entries) {
    states[entity_id] = { entity_id, state, attributes, last_changed: "", last_updated: "" };
    if (registry) entities[entity_id] = { entity_id, ...registry };
  }
  const calls = [];
  return {
    states,
    entities,
    calls,
    callService(domain, service, data) {
      calls.push({ service: `${domain}.${service}`, data, at: clock.now });
      return Promise.resolve();
    },
  };
}

/** The same hass with one entity's state replaced, as HA sends on a change. */
export function withState(hass, entityId, state, attributes) {
  const old = hass.states[entityId];
  return {
    ...hass,
    states: {
      ...hass.states,
      [entityId]: { ...old, entity_id: entityId, state, attributes: attributes ?? old?.attributes ?? {} },
    },
  };
}

export async function mountCard(hass, config = {}) {
  const card = document.createElement("nanit-card");
  card.setConfig({ type: "custom:nanit-card", camera_entity_id: CAMERA, ...config });
  card.hass = hass;
  document.body.appendChild(card);
  await flush();
  return card;
}

export async function setHass(card, hass) {
  card.hass = hass;
  await flush();
}

/** Removes every card and timer, and puts the page and player back. */
export async function reset() {
  document.body.innerHTML = "";
  timers.clear();
  clock.start = clock.now;
  pageHidden = false;
  Object.assign(media, {
    readyState: 4,
    currentTime: 0,
    paused: false,
    progressing: true,
    resumable: true,
    element: "video",
    plays: 0,
  });
  streams.mounted = 0;
  await flush();
}

export const $ = (card, selector) => card.shadowRoot.querySelector(selector);
export const $$ = (card, selector) => [...card.shadowRoot.querySelectorAll(selector)];

export const resetCalls = (hass) => hass.calls.filter((c) => c.service === "nanit.reset_stream");

export function loaderShown(card) {
  const loader = $(card, ".stream-loader");
  return Boolean(loader) && !loader.classList.contains("hidden");
}

export function key(target, type, keyName, init = {}) {
  const ev = new KeyboardEvent(type, { key: keyName, bubbles: true, composed: true, cancelable: true, ...init });
  target.dispatchEvent(ev);
  return ev;
}

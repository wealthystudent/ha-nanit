import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { $, $$, flush, key, makeHass, mountCard, nanitDevice, reset, setHass, withState } from "./harness.mjs";

afterEach(reset);

const label = (el) => el.getAttribute("aria-label");

function moreInfoEvents(card) {
  const events = [];
  card.addEventListener("hass-more-info", (ev) => events.push(ev.detail.entityId));
  return events;
}

describe("accessible names", () => {
  test("icon-only buttons and sliders are named, and toggles give their state", async () => {
    const hass = makeHass();
    const card = await mountCard(withState(hass, "media_player.nursery_sound_machine", "playing", {
      ...hass.states["media_player.nursery_sound_machine"].attributes,
    }));

    const wifi = $(card, ".wifi-btn");
    assert.equal(label(wifi), "Network");
    assert.equal(wifi.getAttribute("aria-haspopup"), "dialog");
    assert.equal(wifi.getAttribute("aria-expanded"), "false");

    const power = $(card, ".power-btn");
    assert.equal(label(power), "Camera power");
    assert.equal(power.getAttribute("aria-pressed"), "true");

    const [light, sound] = $$(card, ".icon-btn");
    assert.equal(label(light), "Night light");
    assert.equal(light.getAttribute("aria-pressed"), "true");
    assert.equal(label(sound), "Sound machine");
    assert.equal(sound.getAttribute("aria-pressed"), "true");

    const sources = $$(card, ".source-icon");
    assert.deepEqual(sources.map((s) => s.getAttribute("title")), ["white noise", "birds"]);
    assert.deepEqual(sources.map((s) => s.getAttribute("aria-pressed")), ["true", "false"]);

    const [brightness, volume] = $$(card, 'input[type="range"]');
    assert.equal(label(brightness), "Night light brightness");
    assert.equal(brightness.getAttribute("aria-valuetext"), "50%");
    assert.equal(label(volume), "Sound machine volume");
    assert.equal(volume.getAttribute("aria-valuetext"), "30%");
  });

  test("toggles that are off say so", async () => {
    const hass = makeHass();
    const card = await mountCard(withState(hass, "light.nursery_night_light", "off", {}));

    assert.equal($(card, ".icon-btn").getAttribute("aria-pressed"), "false");
    assert.equal($$(card, ".icon-btn")[1].getAttribute("aria-pressed"), "false");
  });

  test("the power button of a sleeping camera is not pressed", async () => {
    const card = await mountCard(makeHass(nanitDevice({ power: "off" })));

    assert.equal($(card, ".power-btn").getAttribute("aria-pressed"), "false");
  });

  test("dragging a slider reads out its new value", async () => {
    const card = await mountCard(makeHass());
    const brightness = $(card, 'input[type="range"]');
    brightness.value = "80";
    brightness.dispatchEvent(new Event("input"));

    assert.equal(brightness.getAttribute("aria-valuetext"), "80%");
    assert.equal(brightness.closest(".nanit-slider").style.getPropertyValue("--slider-pct"), "80%");
  });

  test("pills are named after their reading, and unknown readings say unknown", async () => {
    let hass = makeHass();
    hass = withState(hass, "binary_sensor.nursery_motion", "on");
    const card = await mountCard(hass);

    assert.deepEqual(
      $$(card, ".pill").map(label),
      ["Temperature 21.5°C", "Humidity 48.2%", "Motion detected", "Sound quiet"],
    );

    await setHass(card, withState(card.hass, "sensor.nursery_temperature", "unknown"));
    assert.equal(label($(card, ".pill-temp")), "Temperature unknown");
    assert.equal($(card, ".pill-temp").textContent.trim(), "--");

    await setHass(card, withState(card.hass, "sensor.nursery_humidity", "unknown"));
    assert.equal(label($(card, ".pill-humid")), "Humidity unknown");
  });
});

describe("keyboard", () => {
  test("the stream and the pills are buttons in the tab order", async () => {
    const card = await mountCard(makeHass());
    const targets = [$(card, ".stream-click"), ...$$(card, ".pill")];

    assert.equal(targets.length, 5);
    for (const el of targets) {
      assert.equal(el.getAttribute("role"), "button");
      assert.equal(el.getAttribute("tabindex"), "0");
    }
    assert.equal(label($(card, ".stream-click")), "Camera details");
  });

  test("Enter opens more-info on keydown", async () => {
    const card = await mountCard(makeHass());
    const events = moreInfoEvents(card);

    const ev = key($(card, ".stream-click"), "keydown", "Enter");
    assert.ok(ev.defaultPrevented);
    key($(card, ".pill-temp"), "keydown", "Enter");
    assert.deepEqual(events, ["camera.nursery_camera", "sensor.nursery_temperature"]);
  });

  test("Space opens more-info on the keyup after its keydown", async () => {
    const card = await mountCard(makeHass());
    const events = moreInfoEvents(card);
    const pill = $(card, ".pill-humid");

    key(pill, "keydown", " ");
    assert.deepEqual(events, []);
    key(pill, "keyup", " ");
    assert.deepEqual(events, ["sensor.nursery_humidity"]);

    // A keyup alone, as after a keydown on another element, does nothing.
    key(pill, "keyup", " ");
    assert.deepEqual(events, ["sensor.nursery_humidity"]);
  });

  test("held keys, modifiers and other keys do nothing", async () => {
    const card = await mountCard(makeHass());
    const events = moreInfoEvents(card);
    const pill = $(card, ".pill-temp");

    key(pill, "keydown", "Enter", { repeat: true });
    key(pill, "keydown", "Enter", { ctrlKey: true });
    key(pill, "keydown", "a");
    assert.deepEqual(events, []);
    pill.click();
    assert.deepEqual(events, ["sensor.nursery_temperature"]);
  });
});

describe("network popup", () => {
  test("opens as a focused dialog, and Escape closes it and returns focus", async () => {
    const card = await mountCard(makeHass());
    const wifi = $(card, ".wifi-btn");
    wifi.click();
    await flush();

    const popup = $(card, ".network-popup");
    assert.equal(popup.getAttribute("role"), "dialog");
    assert.equal(label(popup), "Network");
    assert.equal(wifi.getAttribute("aria-expanded"), "true");
    assert.equal(card.shadowRoot.activeElement, popup);
    assert.match(popup.textContent, /Nursery WiFi/);
    assert.match(popup.textContent, /-55 dBm · Good/);

    const outside = [];
    const listen = (e) => outside.push(e.key);
    document.addEventListener("keydown", listen);
    const ev = key(popup, "keydown", "Escape");
    document.removeEventListener("keydown", listen);
    await flush();
    assert.ok(ev.defaultPrevented);
    // The Escape stops at the card, so it can't also close a dialog around it.
    assert.deepEqual(outside, []);
    assert.equal($(card, ".network-popup"), null);
    assert.equal(card.shadowRoot.activeElement, $(card, ".wifi-btn"));
  });

  test("Escape with the popup closed is left to the page", async () => {
    const card = await mountCard(makeHass());
    const ev = key($(card, ".wifi-btn"), "keydown", "Escape");

    assert.ok(!ev.defaultPrevented);
  });

  test("tabbing out of the popup closes it", async () => {
    const card = await mountCard(makeHass());
    $(card, ".wifi-btn").click();
    await flush();

    $(card, ".network-popup").dispatchEvent(
      new FocusEvent("focusout", { bubbles: true, composed: true, relatedTarget: $(card, ".power-btn") }),
    );
    await flush();
    assert.equal($(card, ".network-popup"), null);
  });

  test("a click on the backdrop closes it", async () => {
    const card = await mountCard(makeHass());
    $(card, ".wifi-btn").click();
    await flush();
    $(card, ".network-backdrop").click();
    await flush();

    assert.equal($(card, ".network-popup"), null);
  });
});

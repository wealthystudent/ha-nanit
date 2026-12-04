import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import {
  $,
  $$,
  advanceSeconds,
  flush,
  loadBundleAgain,
  makeHass,
  mountCard,
  nanitDevice,
  reset,
  setHass,
  withState,
} from "./harness.mjs";

afterEach(reset);

const text = (card) => card.shadowRoot.textContent.replace(/\s+/g, " ");

describe("camera state", () => {
  test("a camera that is on shows the stream and the controls", async () => {
    const card = await mountCard(makeHass());

    assert.ok($(card, "ha-camera-stream"));
    assert.ok(!text(card).includes("Camera Off"));
    assert.ok($(card, ".control-section-light"));
    assert.ok($(card, ".control-section-sound"));
    assert.match(text(card), /Nursery/);
  });

  test("a sleeping camera shows Camera Off and mounts no stream", async () => {
    const card = await mountCard(makeHass(nanitDevice({ power: "off" })));

    assert.match(text(card), /Camera Off/);
    assert.equal($(card, "ha-camera-stream"), null);
    assert.ok($(card, ".card-content").classList.contains("collapsed"));
    assert.equal($(card, ".controls"), null);
  });

  test("turning the camera off and on mounts a fresh stream", async () => {
    const hass = makeHass();
    const card = await mountCard(hass);
    const first = $(card, "ha-camera-stream");

    await setHass(card, withState(hass, "switch.nursery_camera_power", "off"));
    assert.equal($(card, "ha-camera-stream"), null);

    await setHass(card, withState(hass, "switch.nursery_camera_power", "on"));
    const second = $(card, "ha-camera-stream");
    assert.ok(second);
    assert.notEqual(second, first);
  });

  for (const state of ["unavailable", "unknown"]) {
    test(`an offline camera (power ${state}) keeps the stream mounted`, async () => {
      const card = await mountCard(makeHass(nanitDevice({ power: state })));

      assert.ok($(card, "ha-camera-stream"));
      assert.ok(!text(card).includes("Camera Off"));
    });
  }

  test("an offline camera entity shows the placeholder", async () => {
    const hass = makeHass();
    delete hass.states["camera.nursery_camera"];
    const card = await mountCard(hass);

    assert.equal($(card, "ha-camera-stream"), null);
    assert.ok($(card, ".stream-placeholder"));
  });

  test("read-only mode reads Camera Off from the power sensor and shows no power button", async () => {
    const card = await mountCard(makeHass(nanitDevice({ readOnly: true, power: "off" })));

    assert.match(text(card), /Camera Off/);
    assert.equal($(card, "ha-camera-stream"), null);
    assert.equal($(card, ".power-btn"), null);
  });

  test("read-only mode with the camera on shows the stream", async () => {
    const card = await mountCard(makeHass(nanitDevice({ readOnly: true, power: "on" })));

    assert.ok($(card, "ha-camera-stream"));
    assert.equal($(card, ".power-btn"), null);
  });
});

describe("entity lookup", () => {
  const rename = (entries, from, to) => entries.map((e) => (e[0] === from ? [to, ...e.slice(1)] : e));

  test("a renamed power switch is still found by its registry key", async () => {
    const entries = rename(nanitDevice({ power: "off" }), "switch.nursery_camera_power", "switch.nursery_cam_on");
    const card = await mountCard(makeHass(entries));

    assert.match(text(card), /Camera Off/);
    assert.equal($(card, "ha-camera-stream"), null);
    assert.ok($(card, ".power-btn"));
  });

  test("renamed controls and the renamed WiFi name are still found", async () => {
    let entries = nanitDevice();
    entries = rename(entries, "light.nursery_night_light", "light.lamp");
    entries = rename(entries, "media_player.nursery_sound_machine", "media_player.white_noise");
    entries = rename(entries, "sensor.nursery_wifi_ssid", "sensor.network");
    const card = await mountCard(makeHass(entries));

    assert.ok($(card, ".control-section-light"));
    assert.ok($(card, ".control-section-sound"));
    $(card, ".wifi-btn").click();
    await flush();
    assert.match(text(card), /Nursery WiFi/);
  });

  test("an entity_id ending in _camera_power with another key is not the power switch", async () => {
    const entries = nanitDevice({ power: "on" });
    entries.push([
      "switch.nursery_other_camera_power",
      "off",
      {},
      { device_id: "d1", platform: "nanit", translation_key: "something_else" },
    ]);
    const card = await mountCard(makeHass(entries));

    assert.ok($(card, "ha-camera-stream"));
    assert.ok(!text(card).includes("Camera Off"));
  });

  test("another camera's entities are not used", async () => {
    const entries = [
      ...nanitDevice({ power: "on" }),
      ...nanitDevice({ device: "d2", prefix: "playroom", power: "off" }).filter(([eid]) => !eid.startsWith("camera.")),
    ];
    const hass = makeHass(entries);
    const card = await mountCard(hass);

    assert.ok($(card, "ha-camera-stream"));
    $(card, ".power-btn").click();
    assert.deepEqual(hass.calls.at(-1).data, { entity_id: "switch.nursery_camera_power" });
  });

  test("a camera with no registry entry falls back to entity_id matching", async () => {
    const entries = nanitDevice({ power: "off" }).map(([eid, state, attrs]) => [eid, state, attrs]);
    const card = await mountCard(makeHass(entries));

    assert.match(text(card), /Camera Off/);
  });

  test("temperature and humidity overrides win over the camera's own sensors", async () => {
    const entries = [
      ...nanitDevice(),
      ["sensor.room_temperature", "19", { device_class: "temperature", unit_of_measurement: "°C" }],
      ["sensor.room_humidity", "55", { device_class: "humidity", unit_of_measurement: "%" }],
    ];
    const card = await mountCard(makeHass(entries), {
      temperature_entity_id: "sensor.room_temperature",
      humidity_entity_id: "sensor.room_humidity",
    });

    assert.equal($(card, ".pill-temp").textContent.trim(), "19.0°C");
    assert.equal($(card, ".pill-humid").textContent.trim(), "55.0%");
  });

  test("the stub config picks a Nanit camera", async () => {
    const NanitCard = customElements.get("nanit-card");
    const hass = makeHass([
      ["camera.front_door", "idle", {}, { platform: "other" }],
      ...nanitDevice(),
    ]);

    assert.deepEqual(NanitCard.getStubConfig(hass), {
      type: "custom:nanit-card",
      camera_entity_id: "camera.nursery_camera",
    });
  });
});

describe("controls", () => {
  test("the buttons and sliders call the matching services", async () => {
    const hass = makeHass();
    const card = await mountCard(hass);
    const change = (input, value) => {
      input.value = String(value);
      input.dispatchEvent(new Event("change"));
    };

    $(card, ".power-btn").click();
    $(card, ".control-section-light .icon-btn").click();
    const [brightness, volume] = $$(card, 'input[type="range"]');
    change(brightness, 0);
    change(brightness, 50);
    change(volume, 40);
    $(card, ".control-section-sound .icon-btn").click();
    $$(card, ".source-icon")[1].click();

    assert.deepEqual(
      hass.calls.map((c) => [c.service, c.data]),
      [
        ["switch.toggle", { entity_id: "switch.nursery_camera_power" }],
        ["light.toggle", { entity_id: "light.nursery_night_light" }],
        ["light.turn_off", { entity_id: "light.nursery_night_light" }],
        ["light.turn_on", { entity_id: "light.nursery_night_light", brightness: 128 }],
        ["media_player.volume_set", { entity_id: "media_player.nursery_sound_machine", volume_level: 0.4 }],
        ["media_player.media_play", { entity_id: "media_player.nursery_sound_machine" }],
        ["media_player.select_source", { entity_id: "media_player.nursery_sound_machine", source: "birds.wav" }],
      ],
    );
  });

  test("hide options remove their parts of the card", async () => {
    const card = await mountCard(makeHass(), {
      hide_baby_name: true,
      hide_connectivity_status: true,
      hide_power_button: true,
      hide_night_light: true,
      hide_sound_machine: true,
    });

    assert.equal($(card, ".header"), null);
    assert.equal($(card, ".controls"), null);
    assert.ok($(card, "ha-camera-stream"));
  });
});

describe("updates", () => {
  test("the registry is scanned once, not on every update or watchdog tick", async () => {
    const hass = makeHass();
    let scans = 0;
    hass.entities = new Proxy(hass.entities, {
      ownKeys(target) {
        scans += 1;
        return Reflect.ownKeys(target);
      },
    });
    const card = await mountCard(hass);
    const afterMount = scans;
    for (let i = 0; i < 20; i++) {
      await setHass(card, withState(card.hass, "sensor.nursery_temperature", String(20 + i)));
    }
    await advanceSeconds(60);

    assert.ok(afterMount >= 1);
    assert.equal(scans, afterMount);
  });

  test("an unrelated entity change does not re-render the card", async () => {
    const hass = makeHass();
    const card = await mountCard(hass);
    const stream = $(card, "ha-camera-stream");
    const seen = stream.hass;

    await setHass(card, withState(hass, "sensor.kitchen_temperature", "20"));
    assert.equal(stream.hass, seen);

    await setHass(card, withState(card.hass, "sensor.nursery_temperature", "22"));
    assert.notEqual(stream.hass, seen);
    assert.equal($(card, ".pill-temp").textContent.trim(), "22.0°C");
  });

  test("a card attached again picks up the hass it missed", async () => {
    const hass = makeHass();
    const card = await mountCard(hass);
    card.remove();
    card.hass = withState(hass, "sensor.nursery_temperature", "23");
    document.body.appendChild(card);
    await flush();

    assert.equal($(card, ".pill-temp").textContent.trim(), "23.0°C");
  });
});

describe("registration", () => {
  test("a second copy of the bundle neither throws nor registers the card twice", async () => {
    const first = customElements.get("nanit-card");
    const info = [];
    const original = console.info;
    console.info = (...args) => info.push(args.join(" "));
    try {
      await loadBundleAgain();
    } finally {
      console.info = original;
    }

    assert.equal(customElements.get("nanit-card"), first);
    assert.equal(window.customCards.filter((c) => c.type === "nanit-card").length, 1);
    assert.ok(info.some((line) => line.includes("another copy of the card loaded first")));
  });
});

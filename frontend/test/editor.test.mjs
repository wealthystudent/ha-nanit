import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { flush, makeHass, reset } from "./harness.mjs";

afterEach(reset);

async function mountEditor(config = { type: "custom:nanit-card", camera_entity_id: "camera.nursery_camera" }) {
  const editor = customElements.get("nanit-card").getConfigElement();
  editor.setConfig(config);
  editor.hass = makeHass();
  const changes = [];
  editor.addEventListener("config-changed", (ev) => {
    assert.ok(ev.bubbles && ev.composed);
    changes.push(ev.detail.config);
  });
  document.body.appendChild(editor);
  await flush();
  return { editor, changes };
}

const pickers = (editor) => [...editor.shadowRoot.querySelectorAll("ha-entity-picker")];
const switches = (editor) => [...editor.shadowRoot.querySelectorAll("ha-switch")];

function pick(picker, value) {
  picker.dispatchEvent(new CustomEvent("value-changed", { detail: { value } }));
}

function toggle(sw, checked) {
  sw.checked = checked;
  sw.dispatchEvent(new Event("change"));
}

describe("card editor", () => {
  test("is the card's config element", async () => {
    const { editor } = await mountEditor();
    assert.equal(editor.localName, "nanit-card-editor");
  });

  test("shows the config it was given", async () => {
    const { editor } = await mountEditor({
      type: "custom:nanit-card",
      camera_entity_id: "camera.nursery_camera",
      humidity_entity_id: "sensor.room_humidity",
      hide_power_button: true,
    });

    const [camera, temperature, humidity] = pickers(editor);
    assert.deepEqual(pickers(editor).map((p) => p.label), [
      "Camera Entity",
      "Temperature Entity Override",
      "Humidity Entity Override",
    ]);
    assert.equal(camera.value, "camera.nursery_camera");
    assert.deepEqual(camera.includeDomains, ["camera"]);
    assert.equal(temperature.value, "");
    assert.deepEqual(temperature.includeDomains, ["sensor"]);
    assert.equal(humidity.value, "sensor.room_humidity");
    assert.deepEqual(switches(editor).map((s) => s.checked), [false, false, true, false, false]);
  });

  test("picking a camera sends the new config", async () => {
    const { editor, changes } = await mountEditor();
    pick(pickers(editor)[0], "camera.playroom_camera");

    assert.deepEqual(changes, [{ type: "custom:nanit-card", camera_entity_id: "camera.playroom_camera" }]);
  });

  test("picking the same entity sends nothing", async () => {
    const { editor, changes } = await mountEditor();
    pick(pickers(editor)[0], "camera.nursery_camera");

    assert.deepEqual(changes, []);
  });

  test("clearing an override removes it from the config", async () => {
    const { editor, changes } = await mountEditor({
      type: "custom:nanit-card",
      camera_entity_id: "camera.nursery_camera",
      temperature_entity_id: "sensor.room_temperature",
    });
    pick(pickers(editor)[1], "");

    assert.deepEqual(changes, [{ type: "custom:nanit-card", camera_entity_id: "camera.nursery_camera" }]);
  });

  test("each switch sets its hide option", async () => {
    const { editor, changes } = await mountEditor();
    const keys = [
      "hide_baby_name",
      "hide_connectivity_status",
      "hide_power_button",
      "hide_night_light",
      "hide_sound_machine",
    ];
    switches(editor).forEach((sw) => toggle(sw, true));

    assert.deepEqual(changes.at(-1), {
      type: "custom:nanit-card",
      camera_entity_id: "camera.nursery_camera",
      ...Object.fromEntries(keys.map((k) => [k, true])),
    });
    toggle(switches(editor)[0], false);
    assert.equal(changes.at(-1).hide_baby_name, false);
  });

  test("does not change the config object it was given", async () => {
    const config = { type: "custom:nanit-card", camera_entity_id: "camera.nursery_camera" };
    const { editor } = await mountEditor(config);
    toggle(switches(editor)[0], true);

    assert.deepEqual(config, { type: "custom:nanit-card", camera_entity_id: "camera.nursery_camera" });
  });

  test("each switch is named after its row", async () => {
    const { editor } = await mountEditor();
    const names = [
      "Hide baby name",
      "Hide connectivity status",
      "Hide power button",
      "Hide night light controls",
      "Hide sound machine controls",
    ];

    for (const [i, sw] of switches(editor).entries()) {
      assert.equal(sw.getAttribute("accessible-label"), names[i]);
      assert.equal(sw.getAttribute("aria-label"), names[i]);
      assert.equal(sw.textContent.trim(), names[i]);
      const visible = sw.closest(".toggle-row").querySelector('span[aria-hidden="true"]');
      assert.equal(visible.textContent.trim(), names[i]);
    }
  });

  test("renders nothing before it has hass", async () => {
    const editor = document.createElement("nanit-card-editor");
    editor.setConfig({ type: "custom:nanit-card" });
    document.body.appendChild(editor);
    await flush();

    assert.equal(editor.shadowRoot.querySelector(".editor"), null);
  });
});

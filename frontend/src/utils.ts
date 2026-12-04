import type { HomeAssistant, NanitEntities } from "./types";

export function resolveEntities(
  hass: HomeAssistant,
  cameraEntityId: string,
): NanitEntities {
  const result: NanitEntities = {};
  result.camera = cameraEntityId;

  const regEntry = hass.entities[cameraEntityId];

  if (regEntry?.device_id) {
    // Primary: device_id matching via entity registry
    const siblings: string[] = [];
    const diagnostics: string[] = [];
    for (const eid of deviceEntities(hass, regEntry.device_id)) {
      if (hass.entities[eid].entity_category === "diagnostic") {
        diagnostics.push(eid);
      } else {
        siblings.push(eid);
      }
    }
    assignEntities(result, siblings, hass);
    assignDiagnosticEntities(result, diagnostics, hass);
  } else {
    // Fallback: suffix-based matching from camera entity_id
    const cameraKey = cameraEntityId.split(".")[1] ?? "";
    const candidates = Object.keys(hass.states).filter(
      (eid) =>
        eid !== cameraEntityId &&
        eid.split(".")[1]?.startsWith(cameraKey.split("_camera")[0] || cameraKey),
    );
    assignEntities(result, candidates, hass);
  }

  return result;
}

// Scanning every entity is slow on large installs. HA gives hass.entities a new
// object when the registry changes, so a device's entities are kept until then.
const deviceEntityCache = new WeakMap<object, Map<string, string[]>>();

function deviceEntities(hass: HomeAssistant, deviceId: string): string[] {
  let byDevice = deviceEntityCache.get(hass.entities);
  if (!byDevice) {
    byDevice = new Map();
    deviceEntityCache.set(hass.entities, byDevice);
  }
  let eids = byDevice.get(deviceId);
  if (!eids) {
    eids = Object.keys(hass.entities).filter((eid) => hass.entities[eid].device_id === deviceId);
    byDevice.set(deviceId, eids);
  }
  return eids;
}

// Matches the translation key when the Nanit integration made the entity.
// Unlike the entity_id it survives a rename, so the entity_id is only a fallback.
function hasNanitKey(hass: HomeAssistant, eid: string, key: string, fallback: boolean): boolean {
  const reg = hass.entities[eid];
  if (reg?.platform === "nanit" && reg.translation_key) return reg.translation_key === key;
  return fallback;
}

function assignEntities(result: NanitEntities, eids: string[], hass: HomeAssistant): void {
  for (const eid of eids) {
    const [domain] = eid.split(".", 1);
    const suffix = eid.split(".")[1] ?? "";
    const deviceClass = hass.states[eid]?.attributes.device_class as string | undefined;

    if (domain === "sensor") {
      // Match by device_class (locale-independent)
      if (deviceClass === "temperature") result.temperature = eid;
      else if (deviceClass === "humidity") result.humidity = eid;
      else if (deviceClass === "illuminance") result.light = eid;
    } else if (domain === "binary_sensor") {
      if (deviceClass === "motion" || suffix.endsWith("_motion") || suffix.endsWith("_cloud_motion")) {
        result.motion = eid;
      } else if (deviceClass === "sound" || suffix.endsWith("_sound") || suffix.endsWith("_cloud_sound")) {
        result.sound = eid;
      } else if (
        deviceClass === "power"
        || hasNanitKey(hass, eid, "camera_power", suffix.endsWith("_camera_power"))
      ) {
        result.power_state = eid;
      }
    } else if (
      domain === "switch"
      && hasNanitKey(hass, eid, "camera_power", suffix.endsWith("_camera_power"))
    ) {
      result.power = eid;
    } else if (
      domain === "light"
      && hasNanitKey(hass, eid, "night_light", suffix.endsWith("_night_light") && !suffix.includes("sl_"))
    ) {
      result.night_light = eid;
    } else if (
      domain === "media_player"
      && hasNanitKey(hass, eid, "sound_machine", suffix.endsWith("_sound_machine"))
    ) {
      result.sound_machine = eid;
    }
  }
}

function assignDiagnosticEntities(result: NanitEntities, eids: string[], hass: HomeAssistant): void {
  for (const eid of eids) {
    const [domain] = eid.split(".", 1);
    const suffix = eid.split(".")[1] ?? "";
    const deviceClass = hass.states[eid]?.attributes.device_class as string | undefined;

    if (domain === "sensor") {
      if (deviceClass === "signal_strength") result.wifi_signal = eid;
      else if (deviceClass === "frequency") result.wifi_frequency = eid;
      else if (hasNanitKey(hass, eid, "wifi_ssid", suffix.endsWith("_wifi_ssid"))) result.wifi_ssid = eid;
    }
  }
}

export function isEntityAvailable(hass: HomeAssistant, entityId: string | undefined): boolean {
  if (!entityId) return false;
  const reg = hass.entities[entityId];
  // If registered and disabled, not available
  if (reg?.disabled_by) return false;
  // Available if state exists (even without registry entry)
  return entityId in hass.states;
}

export function getDeviceName(hass: HomeAssistant, cameraEntityId: string): string {
  const state = hass.states[cameraEntityId];
  if (!state) return "Nanit";
  const friendly = (state.attributes.friendly_name as string) ?? "Nanit";
  return friendly.replace(/ Camera$/i, "");
}

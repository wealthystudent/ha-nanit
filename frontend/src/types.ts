export interface HomeAssistant {
  states: Record<string, HassEntity>;
  entities: Record<string, HassEntityRegistryEntry>;
  callService(
    domain: string,
    service: string,
    data?: Record<string, unknown>,
  ): Promise<void>;
}

export interface HassEntity {
  entity_id: string;
  state: string;
  attributes: Record<string, unknown>;
  last_changed: string;
  last_updated: string;
}

export interface HassEntityRegistryEntry {
  entity_id: string;
  device_id?: string;
  disabled_by?: string | null;
  entity_category?: string | null;
  platform: string;
  translation_key?: string | null;
}

export interface NanitCardConfig {
  type: string;
  camera_entity_id?: string;
  temperature_entity_id?: string;
  humidity_entity_id?: string;
  hide_baby_name?: boolean;
  hide_connectivity_status?: boolean;
  hide_power_button?: boolean;
  hide_night_light?: boolean;
  hide_sound_machine?: boolean;
}

export interface NanitEntities {
  camera?: string;
  power?: string;
  // Read-only mode: the camera power binary_sensor that stands in for `power`.
  power_state?: string;
  temperature?: string;
  humidity?: string;
  light?: string;
  motion?: string;
  sound?: string;
  night_light?: string;
  sound_machine?: string;
  wifi_ssid?: string;
  wifi_signal?: string;
  wifi_frequency?: string;
}

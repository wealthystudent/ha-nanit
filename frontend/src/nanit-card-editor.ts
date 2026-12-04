import { LitElement, html, css, nothing } from "lit";
import { property, state } from "lit/decorators.js";
import type { HomeAssistant, NanitCardConfig } from "./types";

type ToggleKey =
  | "hide_baby_name"
  | "hide_connectivity_status"
  | "hide_power_button"
  | "hide_night_light"
  | "hide_sound_machine";

export class NanitCardEditor extends LitElement {
  @property({ attribute: false }) hass!: HomeAssistant;
  @state() private _config!: NanitCardConfig;

  setConfig(config: NanitCardConfig): void {
    this._config = { ...config };
  }

  private _entityChanged(
    key: "camera_entity_id" | "temperature_entity_id" | "humidity_entity_id",
    ev: CustomEvent,
  ): void {
    const value = (ev.detail as { value?: string }).value || undefined;
    if (!this._config || value === this._config[key]) return;

    this._updateConfig({ [key]: value });
  }

  private _toggleChanged(key: ToggleKey, ev: Event): void {
    const checked = (ev.target as HTMLInputElement).checked;
    this._updateConfig({ [key]: checked });
  }

  private _updateConfig(patch: Partial<NanitCardConfig>): void {
    const newConfig = { ...this._config, ...patch };
    for (const [key, value] of Object.entries(patch) as [keyof NanitCardConfig, unknown][]) {
      if (value === undefined) delete newConfig[key];
    }
    this._config = newConfig;

    this.dispatchEvent(
      new CustomEvent("config-changed", {
        bubbles: true,
        composed: true,
        detail: { config: newConfig },
      }),
    );
  }

  // The visible span alone doesn't name ha-switch. Its name comes from
  // aria-label on the mwc switch (HA 2025.12 to 2026.4), from its slotted
  // text on the first webawesome one (2026.5 to 2026.10) and from
  // accessible-label after that.
  private _renderToggle(key: ToggleKey, label: string) {
    return html`
      <label class="toggle-row">
        <span aria-hidden="true">${label}</span>
        <ha-switch
          accessible-label=${label}
          aria-label=${label}
          .checked=${this._config[key] === true}
          @change=${(ev: Event) => this._toggleChanged(key, ev)}
        ><span class="sr-only">${label}</span></ha-switch>
      </label>
    `;
  }

  protected render() {
    if (!this.hass || !this._config) return nothing;

    return html`
      <div class="editor">
        <ha-entity-picker
          .hass=${this.hass}
          .value=${this._config.camera_entity_id || ""}
          .includeDomains=${["camera"]}
          .label=${"Camera Entity"}
          allow-custom-entity
          @value-changed=${(ev: CustomEvent) => this._entityChanged("camera_entity_id", ev)}
        ></ha-entity-picker>
        ${this._renderToggle("hide_baby_name", "Hide baby name")}
        ${this._renderToggle("hide_connectivity_status", "Hide connectivity status")}
        ${this._renderToggle("hide_power_button", "Hide power button")}
        ${this._renderToggle("hide_night_light", "Hide night light controls")}
        ${this._renderToggle("hide_sound_machine", "Hide sound machine controls")}
        <ha-entity-picker
          .hass=${this.hass}
          .value=${this._config.temperature_entity_id || ""}
          .includeDomains=${["sensor"]}
          .label=${"Temperature Entity Override"}
          allow-custom-entity
          @value-changed=${(ev: CustomEvent) => this._entityChanged("temperature_entity_id", ev)}
        ></ha-entity-picker>
        <ha-entity-picker
          .hass=${this.hass}
          .value=${this._config.humidity_entity_id || ""}
          .includeDomains=${["sensor"]}
          .label=${"Humidity Entity Override"}
          allow-custom-entity
          @value-changed=${(ev: CustomEvent) => this._entityChanged("humidity_entity_id", ev)}
        ></ha-entity-picker>
      </div>
    `;
  }

  static styles = css`
    .editor {
      padding: 16px;
    }
    ha-entity-picker {
      display: block;
    }
    .toggle-row {
      align-items: center;
      display: flex;
      justify-content: space-between;
      padding-top: 16px;
    }
    .sr-only {
      clip: rect(0 0 0 0);
      height: 1px;
      overflow: hidden;
      position: absolute;
      white-space: nowrap;
      width: 1px;
    }
  `;
}

if (!customElements.get("nanit-card-editor")) {
  customElements.define("nanit-card-editor", NanitCardEditor);
}

declare global {
  interface HTMLElementTagNameMap {
    "nanit-card-editor": NanitCardEditor;
  }
}

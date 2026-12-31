// Alarm card for the AMT 8000: asks before bypassing open zones.
const STATES = {
  disarmed: ["Desarmado", "mdi:shield-off-outline"],
  armed_away: ["Armado", "mdi:shield-lock"],
  armed_night: ["Noturno", "mdi:shield-moon"],
  armed_home: ["Parcialmente armado", "mdi:shield-half-full"],
  triggered: ["Disparado", "mdi:bell-ring"],
  unavailable: ["Indisponível", "mdi:shield-alert-outline"],
};

const TEMPLATE = `
<style>
  ha-card { padding: 16px; }
  .head { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; }
  .head ha-icon { --mdc-icon-size: 32px; color: var(--secondary-text-color); }
  .head.armed ha-icon { color: var(--success-color, #43a047); }
  .head.triggered ha-icon { color: var(--error-color, #db4437); }
  .name { font-size: 16px; font-weight: 500; }
  .state { color: var(--secondary-text-color); }
  .buttons { display: flex; gap: 8px; }
  button {
    flex: 1; min-height: 48px; padding: 8px 12px; border: 0; border-radius: 12px;
    font: inherit; font-weight: 500; cursor: pointer;
    background: var(--secondary-background-color, #eee); color: var(--primary-text-color);
  }
  button.primary { background: var(--primary-color, #03a9f4); color: var(--text-primary-color, #fff); }
  button:disabled { opacity: 0.5; cursor: default; }
  .note { margin-top: 12px; }
  .error { color: var(--error-color, #db4437); }
  [hidden] { display: none !important; }
  dialog {
    box-sizing: border-box; width: min(420px, calc(100vw - 32px)); padding: 24px;
    border: 0; border-radius: 20px;
    background: var(--card-background-color, #fff); color: var(--primary-text-color);
  }
  dialog::backdrop { background: rgba(0, 0, 0, 0.5); }
  h2 { margin: 0 0 12px; font-size: 20px; font-weight: 500; }
  ul { margin: 12px 0; padding-left: 20px; max-height: 40vh; overflow: auto; }
  li { margin: 6px 0; overflow-wrap: anywhere; }
  p { margin: 0; }
  dialog .buttons { margin-top: 20px; }
</style>
<ha-card>
  <div class="head">
    <ha-icon></ha-icon>
    <div><div class="name"></div><div class="state"></div></div>
  </div>
  <div class="buttons">
    <button id="away">Armar</button>
    <button id="night">Noturno</button>
    <button id="disarm">Desarmar</button>
  </div>
  <div class="note bypassed" hidden></div>
  <div class="note error" role="alert" hidden></div>
</ha-card>
<dialog aria-labelledby="title">
  <h2 id="title">Setores abertos</h2>
  <p class="question"></p>
  <ul></ul>
  <p class="hint" hidden>A lista inclui também os setores internos abertos.</p>
  <div class="buttons">
    <button id="cancel">Cancelar</button>
    <button id="confirm" class="primary">Anular e armar</button>
  </div>
</dialog>`;

class Amt8000AlarmCard extends HTMLElement {
  static getStubConfig(hass) {
    const entity = Object.keys(hass.entities || {}).find(
      (id) => id.startsWith("alarm_control_panel.") && hass.entities[id].platform === "amt8000"
    );
    return { entity: entity || "" };
  }

  static getConfigForm() {
    return {
      schema: [
        {
          name: "entity",
          required: true,
          selector: { entity: { filter: { domain: "alarm_control_panel", integration: "amt8000" } } },
        },
        { name: "name", selector: { text: {} } },
      ],
    };
  }

  setConfig(config) {
    if (!config.entity) throw new Error("Informe a entidade do alarme (entity).");
    this._config = config;
    if (!this.shadowRoot) this._build();
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  getCardSize() {
    return 3;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  _build() {
    this.attachShadow({ mode: "open" }).innerHTML = TEMPLATE;
    this._$ = (selector) => this.shadowRoot.querySelector(selector);
    this._$("#away").addEventListener("click", () => this._arm("away"));
    this._$("#night").addEventListener("click", () => this._arm("night"));
    this._$("#disarm").addEventListener("click", () => this._disarm());
    this._$("#cancel").addEventListener("click", () => this._$("dialog").close());
    this._$("#confirm").addEventListener("click", () => {
      this._$("dialog").close();
      this._arm(this._pending.mode, this._pending.zones);
    });
  }

  _render() {
    if (!this._hass || !this._config) return;
    const entity = this._hass.states[this._config.entity];
    const state = entity ? entity.state : "unavailable";
    const [label, icon] = STATES[state] || ["Desconhecido", "mdi:shield-alert-outline"];
    const attributes = entity ? entity.attributes : {};

    this._$(".name").textContent =
      this._config.name || attributes.friendly_name || this._config.entity;
    this._$(".state").textContent = this._busy ? "Enviando comando…" : label;
    this._$(".head ha-icon").setAttribute("icon", icon);
    this._$(".head").classList.toggle("armed", state.startsWith("armed"));
    this._$(".head").classList.toggle("triggered", state === "triggered");

    const off = this._busy || state === "unavailable";
    this._$("#away").disabled = off || state !== "disarmed";
    this._$("#night").disabled = off || state !== "disarmed";
    // Never lock disarming on the state shown, which can be a few seconds old.
    this._$("#disarm").disabled = off;

    const bypassed = attributes.bypassed_zones || [];
    this._$(".bypassed").hidden = !bypassed.length;
    this._$(".bypassed").textContent = `Setores anulados: ${bypassed.map((z) => z.name).join(", ")}`;
  }

  async _run(action) {
    if (this._busy) return;
    this._busy = true;
    this._$(".error").hidden = true;
    this._render();
    try {
      await action();
    } catch (err) {
      this._$(".error").textContent = (err && err.message) || "Não foi possível concluir o comando.";
      this._$(".error").hidden = false;
    } finally {
      this._busy = false;
      this._render();
    }
  }

  _arm(mode, zones = []) {
    return this._run(async () => {
      const entity_id = this._config.entity;
      const result = await this._hass.callService(
        "amt8000",
        "arm",
        { mode, bypass_zones: zones.map((zone) => zone.number) },
        { entity_id },
        false,
        true
      );
      const response = result.response[entity_id];
      if (response.armed) return;
      if (!response.open_zones.length) {
        throw new Error("A central recusou por setor aberto, mas não informou qual. Tente de novo.");
      }
      this._ask(mode, response.open_zones, zones.length > 0);
    });
  }

  _disarm() {
    return this._run(() =>
      this._hass.callService(
        "alarm_control_panel", "alarm_disarm", {}, { entity_id: this._config.entity }, false
      )
    );
  }

  _ask(mode, zones, again) {
    this._pending = { mode, zones };
    const target = mode === "night" ? "o noturno" : "o alarme";
    this._$(".question").textContent = again
      ? `Ainda há setores abertos e ${target} não foi armado. Anular estes setores e tentar de novo?`
      : `Quer anular estes setores e armar ${target} mesmo assim?`;
    this._$("ul").replaceChildren(
      ...zones.map((zone) => {
        const item = document.createElement("li");
        item.textContent = `${zone.name} (setor ${zone.number})`;
        return item;
      })
    );
    this._$(".hint").hidden = mode !== "night";
    this._$("dialog").showModal();
  }
}

if (!customElements.get("amt8000-alarm-card")) {
  customElements.define("amt8000-alarm-card", Amt8000AlarmCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "amt8000-alarm-card",
    name: "Alarme AMT 8000",
    description: "Arma e desarma, perguntando antes de anular setores abertos.",
  });
}

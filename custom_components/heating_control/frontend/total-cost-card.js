/* Read-only active control summary; numeric bounds are never replaced with zero. */
(() => {
  const valid = v => typeof v === "number" && Number.isFinite(v);
  const fmt = (v, n=2) => valid(v) ? v.toFixed(n) : "—";
  const range = a => Array.isArray(a) && a.length === 2 && a.every(valid)
    ? (a[0] === a[1] ? fmt(a[0]) : fmt(a[0]) + "–" + fmt(a[1])) : "—";
  class TotalCostCard extends HTMLElement {
    setConfig(config) { this.config = config; }
    getCardSize() { return 4; }
    static summary(hass, config) {
      const a = hass.states[config.entity]?.attributes || {};
      const control = a.source_selection?.[config.control_key || "house18"] || {};
      const m = control.schedule_total_cost || {};
      const reason = control.reason || "missing_data";
      let badge = "missing data";
      if (reason.includes("cold_guard") || reason.includes("very_cold_gas_guard")) badge="cold guard";
      else if (reason.includes("manual")) badge="manual";
      else if (reason.includes("hold_") || control.pending_confirmation?.length) badge="waiting";
      else if (reason.includes("near_tie") || reason.includes("uncertainty")) badge="near tie";
      else if (reason.includes("clearly_cheaper")) badge="cheaper";
      else if (reason.includes("no_electric")) badge="no room demand";
      else if (reason.includes("safety") || reason.includes("fallback")) badge="safety";
      const members = m.profiles?.electric || m.electric_schedule_profile || {};
      const metadata = control.profile_metadata || m.profile_metadata || m.assumptions || {};
      const electricEntities = new Set(metadata.electric_entities || []);
      const rooms = Object.entries(members).filter(([e,d]) => electricEntities.has(e) &&
        e !== metadata.gas_entity && d.should_be_active && d.hvac_mode === "heat").map(([e]) =>
          hass.states[e]?.attributes?.friendly_name || e.replace("climate.",""));
      return { source:control.selected_source || "—", badge, mode:m.mode || "off",
        gas:range(m.gas_total_eur_h), electric:range(m.electric_total_eur_h),
        savings:range(m.savings_eur_h), percent:fmt(m.savings_percent,0),
        price:fmt(m.electricity_price_eur_kwh,3), threshold:fmt(m.break_even_electricity_eur_kwh,3),
        gasBar:m.gas_total_eur_h?.[1], electricBar:m.electric_total_eur_h?.[1],
        rooms, reason, missing:m.missing || m.missing_calibration || [],
        confidence:m.confidence || (m.missing?.length ? "commissioning required" : "—") };
    }
    set hass(hass) {
      if (!this.config) return;
      const s = TotalCostCard.summary(hass,this.config);
      if (!this.shadowRoot) this.attachShadow({mode:"open"});
      // Static scaffold only; state-derived labels enter through textContent.
      this.shadowRoot.innerHTML = `<style>:host{display:block}ha-card{padding:16px}.top,.pair{display:flex;justify-content:space-between;gap:12px}.source{font-size:22px;font-weight:700}.chip,#badge,#mode{border-radius:12px;padding:3px 8px;background:var(--secondary-background-color);font-size:12px}.pair>div{flex:1}.number{font-size:27px;font-weight:600}.label,summary{font-size:12px;color:var(--secondary-text-color)}.track{height:5px;background:var(--divider-color);margin:7px 0}.bar{height:5px;background:var(--primary-color)}#gb{background:#e59838}#rooms{display:flex;gap:5px;flex-wrap:wrap;margin:10px 0}details{margin-top:8px}button{border:0;background:none;color:var(--primary-color);cursor:pointer}#missing{overflow-wrap:anywhere;font-size:12px}</style><ha-card><div class="top"><span id="source" class="source"></span><span id="badge"></span><span id="mode"></span></div><div class="pair"><div><div class="label">Gas €/h</div><div id="gas" class="number"></div><div class="track"><div id="gb" class="bar"></div></div></div><div><div class="label">Electric €/h</div><div id="electric" class="number"></div><div class="track"><div id="eb" class="bar"></div></div></div></div><div class="label">Potential savings</div><div id="savings"></div><div class="pair"><div><span class="label">Electricity now</span><div id="price"></div></div><div><span class="label">Switch below</span><div id="threshold"></div></div></div><div id="rooms"></div><details><summary>Decision details</summary><div id="reason"></div><div id="confidence"></div><div id="missing"></div><button id="more">Assumptions & diagnostics</button></details></ha-card>`;
      const root=this.shadowRoot;
      const set=(id,value)=>{root.getElementById(id).textContent=value;};
      set("source",s.source.toUpperCase()); set("badge",s.badge); set("mode",s.mode);
      set("gas",s.gas); set("electric",s.electric);
      set("savings",s.savings+" €/h  ·  "+s.percent+"%");
      set("price",s.price+" €/kWh"); set("threshold",s.threshold+" €/kWh");
      const max=Math.max(s.gasBar||0,s.electricBar||0);
      for(const [id,v] of [["gb",s.gasBar],["eb",s.electricBar]]) {
        root.getElementById(id).style.width=valid(v)&&max>0?Math.max(0,100*v/max)+"%":"0%";
      }
      for(const room of s.rooms) { const chip=document.createElement("span"); chip.className="chip"; chip.textContent=room;root.getElementById("rooms").append(chip); }
      if (!s.rooms.length) set("rooms","—");
      set("reason",s.reason); set("confidence",s.confidence);
      set("missing",s.missing.length ? s.missing.join(" · ") : "—");
      root.getElementById("more").onclick=()=>this.dispatchEvent(new CustomEvent("hass-more-info",{
        detail:{entityId:this.config.entity},bubbles:true,composed:true}));
    }
  }
  customElements.define("heating-control-total-cost-card", TotalCostCard);
})();

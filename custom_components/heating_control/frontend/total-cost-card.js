/* Active control summary. Physical EUR/h blocks render only for the physical
   total-cost model; the relative heat-ratio policy renders delivered-heat
   ct/kWh, an editable allowed-ratio table (Save calls the validated service)
   and its own diagnostics, with the controlling reason shown prominently. */
(() => {
  const valid = v => typeof v === "number" && Number.isFinite(v);
  const fmt = (v, n=2) => valid(v) ? v.toFixed(n) : "—";
  const ct = v => valid(v) ? (v * 100).toFixed(1) : "—";
  const range = a => Array.isArray(a) && a.length === 2 && a.every(valid)
    ? (a[0] === a[1] ? fmt(a[0]) : fmt(a[0]) + "–" + fmt(a[1])) : "—";
  class TotalCostCard extends HTMLElement {
    setConfig(config) { this.config = config; }
    getCardSize() { return 4; }

    // Pure ratio validation: positive, nonincreasing, exactly three values.
    // Returns { allowed_ratios: [...] } or { error: "..." }. Kept static so the
    // frontend tests can exercise save-time validation without a live DOM.
    static parseRatios(values) {
      if (!Array.isArray(values) || values.length !== 3)
        return { error: "Fill in all three limits (1, 2 and 3 or more rooms)." };
      const nums = values.map(v => {
        if (v == null || String(v).trim() === "") return null;
        const n = Number(v);
        return Number.isFinite(n) ? n : null;
      });
      if (nums.some(n => n === null))
        return { error: "Each limit must be a number." };
      if (nums.some(n => n <= 0))
        return { error: "Each limit must be more than 0." };
      if (!(nums[0] >= nums[1] && nums[1] >= nums[2]))
        return { error: "More rooms cannot have a higher limit than fewer rooms." };
      return { allowed_ratios: nums };
    }

    static missingText(code, name = e => e) {
      const at = String(code).indexOf(":");
      const kind = at < 0 ? String(code) : code.slice(0, at);
      const who = at < 0 ? "" : code.slice(at + 1).split(",").map(name).join(", ");
      const words = {gas_cost_estimate: "the gas price is missing or too old",
        gas_price_efficiency: "the gas price or the efficiency of the boiler is not valid",
        electric_cost_estimate: "the electricity price is missing or too old for", electric_tariff: "no electricity price for",
        non_comparable_scope: "gas and electricity prices do not include the same costs for", cop: "no efficiency entered for",
        electric_source_type: "no heat type entered for", unmapped_electric_request: "not in the price rule:",
        model_error: "the calculation failed"};
      return ((words[kind] || kind.replace(/_/g, " ")) + " " + who).trim();
    }

    // A "—" always comes with the reason why there is nothing to show.
    static whyEmpty(rr, name) {
      if ((rr.missing || []).length) return "No comparison: " + rr.missing.map(x => TotalCostCard.missingText(x, name)).join("; ") + ".";
      if (!rr.counted_zones) return "No comparison now: no electric room asks for heat.";
      return "No comparison now.";
    }

    static summary(hass, config) {
      const a = hass.states[config.entity]?.attributes || {};
      // Reliable entry_id: strategy config first, then the diagnostic attribute.
      const entryId = config.entry_id || a.entry_id || null;
      const control = a.source_selection?.[config.control_key || "source"] || {};
      const m = control.schedule_total_cost || {};
      const rr = control.relative_heat_ratio || {};
      const reason = control.reason || "missing_data";
      const name = e => hass.states[e]?.attributes?.friendly_name || e.replace("climate.","");
      const relativeActive = rr.mode === "active";
      let badge = "no data";
      if (reason.includes("cold_guard") || reason.includes("very_cold_gas_guard")) badge="very cold";
      else if (reason.includes("manual")) badge="by hand";
      else if (reason.includes("hold_") || control.pending_confirmation?.length) badge="waiting";
      else if (reason.includes("near_tie") || reason.includes("uncertainty")) badge="about the same";
      else if (reason.includes("clearly_cheaper")) badge="cheaper";
      else if (reason.includes("no_electric") || reason.includes("no_eligible_zone")) badge="no room asks";
      else if (reason.includes("safety") || reason.includes("fallback") || reason.includes("scope_invalid") || reason.includes("missing_inputs")) badge="safe choice";
      const members = m.profiles?.electric || m.electric_schedule_profile || {};
      const metadata = control.profile_metadata || m.profile_metadata || m.assumptions || {};
      const electricEntities = new Set(metadata.electric_entities || []);
      const rooms = Object.entries(members).filter(([e,d]) => electricEntities.has(e) &&
        e !== metadata.gas_entity && d.should_be_active && d.hvac_mode === "heat").map(([e]) =>
          hass.states[e]?.attributes?.friendly_name || e.replace("climate.",""));
      const table = rr.allowed_ratios || [];
      const ratio = { active: relativeActive,
        electricHeat: ct(rr.electric_heat_eur_kwh), gasHeat: ct(rr.gas_heat_eur_kwh),
        current: fmt(rr.current_ratio,2), allowed: fmt(rr.allowed_ratio,2),
        zones: rr.counted_zones ?? "—",
        threshold: ct(rr.electricity_tariff_threshold_eur_kwh),
        empty: valid(rr.current_ratio) ? "" : TotalCostCard.whyEmpty(rr, name),
        label: "A rule of thumb with your own limits, not a measurement.",
        missing: rr.missing || [],
        rows: [fmt(table[0],2), fmt(table[1],2), fmt(table[2],2)],
        rawRows: table };
      // Relative mode uses ratio diagnostics; physical mode uses total-cost
      // diagnostics. Never show a physical commissioning warning in relative mode.
      const missing = relativeActive
        ? (rr.missing || []).map(x => TotalCostCard.missingText(x, name))
        : (m.missing || m.missing_calibration || []);
      return { source:control.selected_source || "—", badge,
        mode: relativeActive ? "price rule" : ({active:"cost model",shadow_only:"cost model, only watching"}[m.mode] || "cost model off"),
        relativeActive, entryId,
        gas:range(m.gas_total_eur_h), electric:range(m.electric_total_eur_h),
        savings:range(m.savings_eur_h), percent:fmt(m.savings_percent,0),
        price:ct(m.electricity_price_eur_kwh), threshold:ct(m.break_even_electricity_eur_kwh),
        gasBar:m.gas_total_eur_h?.[1], electricBar:m.electric_total_eur_h?.[1],
        rooms, reason, reasonText: control.reason_text || reason.replace(/[_:]/g," "), missing,
        confidence: relativeActive
          ? ""
          : (m.confidence || (m.missing?.length ? "commissioning required" : "—")),
        ratio };
    }

    _saveRatios(hass) {
      const root = this.shadowRoot;
      const ids = ["rT0","rT1","rT2"];
      const values = ids.map(id => root.getElementById(id).value);
      const msg = root.getElementById("rSaveMsg");
      const parsed = TotalCostCard.parseRatios(values);
      if (parsed.error) { msg.textContent = "Error: " + parsed.error; return; }
      const entryId = this._entryId;
      if (!entryId) { msg.textContent = "Error: the integration did not answer"; return; }
      msg.textContent = "Saving…";
      hass.callService("heating_control", "set_relative_heat_ratio",
        { entry_id: entryId, allowed_ratios: parsed.allowed_ratios })
        .then(() => { msg.textContent = "Saved."; })
        .catch(err => { msg.textContent = "Error: " + (err && err.message ? err.message : String(err)); });
    }

    set hass(hass) {
      if (!this.config) return;
      const s = TotalCostCard.summary(hass,this.config);
      this._entryId = s.entryId;
      // The static scaffold is built once: rebuilding it on every state update
      // wiped values being typed. State-derived labels enter through textContent.
      if (!this._built) { this._built=true; if (!this.shadowRoot) this.attachShadow({mode:"open"}); this.shadowRoot.innerHTML = `<style>:host{display:block}ha-card{padding:16px}.top,.pair{display:flex;justify-content:space-between;gap:12px}.source{font-size:22px;font-weight:700}.chip,#badge,#mode{border-radius:12px;padding:3px 8px;background:var(--secondary-background-color);font-size:12px}.pair>div{flex:1}.number{font-size:27px;font-weight:600}.label,summary{font-size:12px;color:var(--secondary-text-color)}.track{height:5px;background:var(--divider-color);margin:7px 0}.bar{height:5px;background:var(--primary-color)}#gb{background:#e59838}#rooms{display:flex;gap:5px;flex-wrap:wrap;margin:10px 0}.reasonline{font-size:13px;color:var(--primary-text-color);margin:8px 0}.ratiosection{border-top:1px solid var(--divider-color);margin-top:12px;padding-top:10px}.rrow{display:flex;justify-content:space-between;gap:10px;font-size:13px;margin:3px 0}.rrow .rv{font-weight:600}.rtable{width:100%;border-collapse:collapse;margin:6px 0;font-size:12px}.rtable td,.rtable th{padding:3px 6px;text-align:right}.rtable th{color:var(--secondary-text-color);font-weight:500}.rtable input{width:70px;text-align:right}.rlabel{font-size:11px;color:var(--secondary-text-color)}#rSaveMsg{font-size:12px;color:var(--primary-color)}details{margin-top:8px}button{border:0;background:none;color:var(--primary-color);cursor:pointer}#missing{overflow-wrap:anywhere;font-size:12px}</style><ha-card><div class="top"><span id="source" class="source"></span><span id="badge"></span><span id="mode"></span></div><div id="reasonline" class="reasonline"></div><div id="physical"><div class="pair"><div><div class="label">Gas, € per hour</div><div id="gas" class="number"></div><div class="track"><div id="gb" class="bar"></div></div></div><div><div class="label">Electric, € per hour</div><div id="electric" class="number"></div><div class="track"><div id="eb" class="bar"></div></div></div></div><div class="label">Potential savings</div><div id="savings"></div><div class="pair"><div><span class="label">Electricity now</span><div id="price"></div></div><div><span class="label">Switch below</span><div id="threshold"></div></div></div></div><div id="ratio" class="ratiosection"><div class="pair"><div><span class="label">Electric heat, per kWh</span><div id="rEh" class="number"></div></div><div><span class="label">Gas heat, per kWh</span><div id="rGh" class="number"></div></div></div><div class="rrow"><span>Electric heat costs now</span><span class="rv" id="rCur"></span></div><div class="rrow"><span>Electric may cost at most</span><span class="rv" id="rAll"></span></div><div class="rrow"><span>Rooms asking for electric heat</span><span class="rv" id="rZones"></span></div><div class="rrow"><span>Electric when the power price is below</span><span class="rv" id="rThr"></span></div><div id="rEmpty" class="reasonline"></div><div class="label">Highest cost of electric heat, gas = 1</div><table class="rtable"><tr><th>1 room</th><th>2 rooms</th><th>3 or more</th></tr><tr><td><input id="rT0" type="number" inputmode="decimal" step="0.01" min="0"></td><td><input id="rT1" type="number" inputmode="decimal" step="0.01" min="0"></td><td><input id="rT2" type="number" inputmode="decimal" step="0.01" min="0"></td></tr></table><div class="rrow"><button id="save">Save limits</button><span id="rSaveMsg"></span></div><div id="rLabel" class="rlabel"></div></div><div id="rooms"></div><details><summary>Decision details</summary><div id="reason"></div><div id="confidence"></div><div id="missing"></div><button id="more">All details</button></details></ha-card>`; }
      const root=this.shadowRoot;
      const set=(id,value)=>{root.getElementById(id).textContent=value;};
      set("source",({gas:"Gas",electric:"Electric",legacy:"Own schedules"})[s.source] || (s.source==="—"?"Not known":s.source)); set("badge",s.badge); set("mode",s.mode);
      set("reasonline",s.reasonText.charAt(0).toUpperCase()+s.reasonText.slice(1)+".");
      // Physical blocks only in physical (non-relative) mode.
      root.getElementById("physical").style.display = s.relativeActive ? "none" : "block";
      set("gas",s.gas); set("electric",s.electric);
      set("savings",s.savings+" €/h  ·  "+s.percent+"%");
      set("price",s.price+" ct/kWh"); set("threshold",s.threshold+" ct/kWh");
      const max=Math.max(s.gasBar||0,s.electricBar||0);
      for(const [id,v] of [["gb",s.gasBar],["eb",s.electricBar]]) {
        root.getElementById(id).style.width=valid(v)&&max>0?Math.max(0,100*v/max)+"%":"0%";
      }
      const r=s.ratio||{};
      root.getElementById("ratio").style.display=r.active?"block":"none";
      set("rEh",r.active&&!r.empty?r.electricHeat+" ct":"—");
      set("rGh",r.active&&r.gasHeat!=="—"?r.gasHeat+" ct":"—");
      set("rEmpty",r.empty||"");
      set("rCur",r.active&&!r.empty?r.current+" × gas":"—");
      set("rAll",r.active&&!r.empty?r.allowed+" × gas":"—");
      set("rZones",r.active?String(r.zones):"—");
      set("rThr",r.active&&!r.empty?r.threshold+" ct/kWh":"—");
      const inputs=["rT0","rT1","rT2"];
      for(let i=0;i<3;i++){
        const el=root.getElementById(inputs[i]);
        const stored = r.active && Array.isArray(r.rawRows) && r.rawRows[i] != null ? String(r.rawRows[i]) : "";
        // Follow the stored value only while the field holds no unsaved edit.
        if (this._shownRatios?.[i] === undefined || el.value === this._shownRatios[i]) el.value = stored;
        (this._shownRatios ??= [])[i] = stored;
      }
      set("rLabel",r.active?r.label:"");
      root.getElementById("save").onclick=()=>this._saveRatios(hass);
      set("rooms","");
      for(const room of s.rooms) { const chip=document.createElement("span"); chip.className="chip"; chip.textContent=room;root.getElementById("rooms").append(chip); }
      if (!s.rooms.length) set("rooms","");
      set("reason","Technical name: "+s.reason); set("confidence",s.confidence);
      set("missing",s.missing.length ? "Missing: " + s.missing.join("; ") : "Nothing is missing.");
      root.getElementById("more").onclick=()=>this.dispatchEvent(new CustomEvent("hass-more-info",{
        detail:{entityId:this.config.entity},bubbles:true,composed:true}));
    }
  }
  customElements.define("heating-control-total-cost-card", TotalCostCard);
})();

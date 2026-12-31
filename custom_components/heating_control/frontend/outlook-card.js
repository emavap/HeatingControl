/* Heating Control - heating cost outlook card (informational, read-only).
 * ONE shared time graph of delivered-heat cost (EUR/kWh, lower = cheaper) for every
 * configured heater, rendered live from sensor.heating_control_heating_outlook. Tap or
 * drag on the graph to read price, forecast temperature, COP and cost at that time.
 * Colour is never the only signal: lines differ by dash pattern and the legend and the
 * readout name every heater. No data is baked into the dashboard layout; nothing here
 * writes to Home Assistant. */
(() => {
  const REASONS = {
    forecast_entity_missing: "The electricity price forecast sensor was not found.",
    forecast_entity_unavailable: "The electricity price forecast sensor is unavailable.",
    forecast_stale: "The published price forecast is stale; not showing old prices.",
    forecast_expired: "The published price forecast has ended.",
    forecast_has_no_intervals: "The forecast contains no price intervals.",
    forecast_has_no_valid_intervals: "The forecast contains no valid price intervals.",
    forecast_unit_must_be_EUR_per_kWh: "Forecast prices are not in EUR/kWh; not showing them.",
    forecast_does_not_match_current_all_in_price: "The forecast does not match the current all-in price; not showing it.",
    no_future_forecast_slots: "No future price intervals are published yet.",
    outdoor_temperature_unavailable: "No weather forecast temperature: heat-pump COP unknown.",
    heat_pump_temperature_unavailable: "No weather forecast temperature: heat-pump COP unknown.",
    heat_pump_temperature_unavailable_for_some_intervals: "Some intervals have no forecast temperature (COP unknown).",
    outdoor_outside_cop_curve: "Forecast temperature is outside the assumed COP curve; no estimate there.",
    non_comparable_cost_scope: "Gas and electricity prices have different cost scopes.",
    price_stale: "Gas price is stale.",
    price_scope_unknown: "Gas price cost scope is unknown.",
    price_unit_must_be_EUR_per_kWh: "Gas price unit is not supported.",
    price_entity_missing: "Gas price sensor not found.",
    invalid_price: "Gas price is invalid.",
    weather_entity_not_configured: "No weather entity found for the temperature forecast.",
    weather_entity_ambiguous: "Several weather entities exist; choose one (outlook_weather_entity).",
    weather_entity_unavailable: "The weather entity is unavailable.",
    weather_hourly_forecast_unsupported: "The weather entity has no hourly forecast.",
    weather_forecast_fetch_failed: "The hourly weather forecast could not be fetched.",
    weather_hourly_forecast_unavailable: "The weather entity returned no hourly forecast.",
    weather_forecast_stale: "The weather forecast is stale.",
    weather_not_fetched: "The weather forecast has not been fetched yet.",
  };
  const friendly = (r) => (r ? REASONS[r] || String(r).replace(/_/g, " ") : "");
  const esc = (v) =>
    String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const eur = (v) => (v === null || v === undefined || !Number.isFinite(v) ? "–" : `${v < 0 ? "−" : ""}${(Math.abs(v) * 100).toFixed(1)}`);
  // Colour-blind-safe palette (Okabe-Ito) plus a dash pattern per kind.
  const PALETTE = ["#0072B2", "#009E73", "#CC79A7", "#56B4E9", "#D55E00", "#999999"];
  const GAS_COLOR = "#E69F00";
  const DASH = { gas: "7 4", electric_resistance: "2 3", heat_pump: "" };
  const STORE_MODELS = "heating-preview-models";
  const STORE_HIDDEN = "heating-outlook-hidden";
  const STORE_BANDS = "heating-outlook-bands";
  const W = 480, H = 300, L = 46, R = 8, T = 10, B = 22;

  const readJson = (key, fallback) => {
    try {
      const v = JSON.parse(localStorage.getItem(key) || "null");
      return v && typeof v === "object" ? v : fallback;
    } catch (e) {
      return fallback;
    }
  };

  class HeatingControlOutlookCard extends HTMLElement {
    setConfig(config) {
      if (!config || !config.entity) throw new Error("entity is required");
      this._config = config;
      if (!this.shadowRoot) {
        this.attachShadow({ mode: "open" });
        this._bind();
      }
      this._render();
    }
    set hass(hass) {
      this._hass = hass;
      const st = hass.states[this._config && this._config.entity];
      if (st !== this._state) {
        this._state = st;
        this._render();
      }
    }
    getCardSize() { return 6; }
    _nowTs() { return Math.floor(Date.now() / 1000); }
    connectedCallback() {
      this._timer = setInterval(() => { if (!this._dragging) this._render(); }, 30000);
    }
    disconnectedCallback() { clearInterval(this._timer); }

    _bind() {
      const root = this.shadowRoot;
      root.addEventListener("change", (e) => {
        const el = e.target;
        if (!el.dataset || !el.dataset.entity) return;
        const models = readJson(STORE_MODELS, {});
        const m = models[el.dataset.entity] || (models[el.dataset.entity] = {});
        m[el.dataset.field] = el.value;
        try { localStorage.setItem(STORE_MODELS, JSON.stringify(models)); } catch (err) { this._storageError = true; }
        this._render();
      });
      root.addEventListener("click", (e) => {
        const btn = e.target.closest && e.target.closest("[data-toggle]");
        if (btn) {
          const id = btn.dataset.toggle;
          const hidden = new Set(readJson(STORE_HIDDEN, []));
          hidden.has(id) ? hidden.delete(id) : hidden.add(id);
          try { localStorage.setItem(STORE_HIDDEN, JSON.stringify([...hidden])); } catch (err) { this._storageError = true; }
          this._render();
          return;
        }
        if (e.target.closest && e.target.closest("[data-bands]")) {
          try { localStorage.setItem(STORE_BANDS, this._bandsOn() ? "0" : "1"); } catch (err) { this._storageError = true; }
          this._render();
          return;
        }
        if (e.target.closest && e.target.closest("[data-reset]")) {
          try { localStorage.removeItem(STORE_MODELS); } catch (err) { /* ignore */ }
          this._render();
        }
      });
      root.addEventListener("toggle", (e) => {
        if (e.target && e.target.classList && e.target.classList.contains("why")) this._whyOpen = e.target.open;
      }, true);
      const move = (e) => {
        const svg = e.target.closest && e.target.closest(".chart");
        if (!svg || !this._m) return;
        const rect = svg.getBoundingClientRect();
        if (!rect.width) return;
        const x = ((e.clientX - rect.left) / rect.width) * W;
        const frac = (x - L) / (W - L - R);
        const i = Math.max(0, Math.min(this._m.n - 1, Math.floor(frac * this._m.n)));
        this._sel = i;
        this._updateSelection();
      };
      root.addEventListener("pointerdown", (e) => { this._dragging = true; move(e); });
      root.addEventListener("pointermove", (e) => { if (this._dragging || e.pointerType === "mouse") move(e); });
      const end = () => { this._dragging = false; };
      root.addEventListener("pointerup", end);
      root.addEventListener("pointercancel", end);
    }

    _fmt(ts, withDay) {
      const tz = (this._hass && this._hass.config && this._hass.config.time_zone) || "Europe/Brussels";
      const opts = { timeZone: tz, hour: "2-digit", minute: "2-digit", hour12: false };
      if (withDay) Object.assign(opts, { weekday: "short" });
      return new Intl.DateTimeFormat("en-GB", opts).format(new Date(ts * 1000));
    }

    /* Pure model: everything the graph, legend, readout and summary need. */
    _model(a, now) {
      const iv = Array.isArray(a.intervals) ? a.intervals : [];
      const first = iv.findIndex((r) => r[1] > now);
      if (first < 0) return null;
      const view = iv.slice(first);
      const n = view.length;
      const temps = ((a.temperature || {}).values || []).slice(first);
      const basis = ((a.temperature || {}).basis || []).slice(first);
      const overrides = readJson(STORE_MODELS, {});
      const gas = a.gas && a.gas.status === "estimate" && a.gas.scope === "variable_all_in" ? a.gas : null;
      const hidden = new Set(readJson(STORE_HIDDEN, []));
      let ci = 0;
      const series = (a.devices || []).map((d) => {
        const color = d.heat_source === "gas" ? GAS_COLOR : PALETTE[ci++ % PALETTE.length];
        const o = overrides[d.entity];
        const kind = (o && o.kind) || d.heat_source || "unknown";
        let cost, low, high, cop = null, override = false;
        const base = (d.costs || []).slice(first);
        const f = o && Number(o.factor);
        if (o && Object.prototype.hasOwnProperty.call(o, "factor") && Number.isFinite(f) && f > 0 && (kind === "heat_pump" || f <= 1)) {
          override = true;
          const u = kind === "heat_pump" ? 0.25 : 0;
          cost = []; low = []; high = []; cop = [];
          view.forEach((r) => {
            const p = kind === "gas" ? (gas ? gas.price : null) : r[2];
            if (p === null || p === undefined || kind === "unknown") { cost.push(null); low.push(null); high.push(null); cop.push(null); return; }
            const bounds = [p / (f * (1 - u)), p / (f * (1 + u))].sort((x, y) => x - y);
            cost.push(p / f); low.push(bounds[0]); high.push(bounds[1]); cop.push(f);
          });
        } else {
          cost = base.map((c) => (c ? c[0] : null));
          low = base.map((c) => (c ? c[1] : null));
          high = base.map((c) => (c ? c[2] : null));
          while (cost.length < n) { cost.push(null); low.push(null); high.push(null); }
          cop = Array.isArray(d.cop) ? d.cop.slice(first) : (d.heat_source === "heat_pump" || d.factor ? new Array(n).fill(d.factor || null) : null);
        }
        const known = cost.filter((v) => v !== null && Number.isFinite(v)).length;
        return { id: d.entity, label: d.label || d.entity, coverage: d.coverage || "", kind, color, dash: DASH[kind] || "", cost, low, high, cop, known, unknown: n - known, override, reason: d.reason, factor: d.factor, assumption: d.assumption, hidden: hidden.has(d.entity) };
      });
      return { iv: view, n, first, temps, basis, series, gas, t0: view[0][0], t1: view[n - 1][1], nowIdx: view.findIndex((r) => r[0] <= now && now < r[1]) };
    }

    _summary(m) {
      const i = m.nowIdx >= 0 ? m.nowIdx : 0;
      const rows = m.series.filter((s) => s.known && s.cost[i] !== null && Number.isFinite(s.cost[i]))
        .map((s) => ({ s, c: s.cost[i], lo: s.low[i], hi: s.high[i] })).sort((x, y) => x.c - y.c);
      const out = { i, rows, cheapest: rows[0] || null, overlap: null, preferred: null };
      if (rows.length > 1) out.overlap = rows[1].lo <= rows[0].hi;
      const gasRow = rows.find((r) => r.s.kind === "gas");
      const electric = rows.filter((r) => r.s.kind !== "gas");
      if (gasRow && electric.length) {
        const best = electric.reduce((a, b) => (b.c < a.c ? b : a));
        if (best.hi < gasRow.c) out.preferred = { s: best.s, c: best.c, source: "electric", reason: "electric_clearly_cheaper" };
        else out.preferred = { s: gasRow.s, c: gasRow.c, source: "gas", reason: "gas_wins_tie_or_overlap" };
      } else if (rows.length) out.preferred = { s: rows[0].s, c: rows[0].c, source: rows[0].s.kind, reason: "only_known_source" };
      return out;
    }

    _chart(m) {
      const vis = m.series.filter((s) => !s.hidden && s.known);
      const vals = [];
      const bands = this._bandsOn();
      vis.forEach((s) => { s.cost.forEach((v) => { if (v !== null && Number.isFinite(v)) vals.push(v); });
        if (bands) [...s.low, ...s.high].forEach((v) => { if (v !== null && v !== undefined && Number.isFinite(v)) vals.push(v); }); });
      if (!vals.length) return `<div class="sm">Nothing to plot: choose a heater below.</div>`;
      let lo = Math.min(...vals), hi = Math.max(...vals);
      if (lo > 0) lo = Math.min(lo, 0);
      const pad = (hi - lo || 0.01) * 0.08;
      const y0 = lo < 0 ? lo - pad : lo, y1 = hi + pad;
      const X = (t) => L + ((t - m.t0) / (m.t1 - m.t0)) * (W - L - R);
      const Y = (v) => H - B - ((v - y0) / (y1 - y0)) * (H - B - T);
      const grid = [0, 1, 2, 3].map((k) => {
        const v = y0 + ((y1 - y0) * k) / 3;
        return `<line x1="${L}" x2="${W - R}" y1="${Y(v)}" y2="${Y(v)}" class="gr"/><text x="${L - 4}" y="${Y(v) + 3}" text-anchor="end" class="ax">${eur(v)}</text>`;
      }).join("");
      const span = m.t1 - m.t0, step = Math.max(3600, Math.ceil(span / 4 / 3600) * 3600);
      let ticks = "";
      for (let t = Math.ceil(m.t0 / step) * step; t < m.t1; t += step) {
        const lbl = this._fmt(t);
        ticks += `<text x="${X(t)}" y="${H - 6}" text-anchor="middle" class="ax">${lbl === "00:00" ? this._fmt(t, true) : lbl}</text>`;
      }
      const zero = y0 < 0 && y1 > 0 ? `<line x1="${L}" x2="${W - R}" y1="${Y(0)}" y2="${Y(0)}" class="zr"/>` : "";
      const bandSvg = bands ? vis.map((s) => {
        let d = "", run = [];
        const flush = () => {
          if (run.length) {
            d += `M${run.map((r) => `${r.xa.toFixed(1)},${Y(r.hi).toFixed(1)}L${r.xb.toFixed(1)},${Y(r.hi).toFixed(1)}`).join("L")}L${run.slice().reverse().map((r) => `${r.xb.toFixed(1)},${Y(r.lo).toFixed(1)}L${r.xa.toFixed(1)},${Y(r.lo).toFixed(1)}`).join("L")}Z`;
          }
          run = [];
        };
        s.cost.forEach((v, i) => {
          const lo = s.low[i], hi = s.high[i];
          if (v === null || lo === null || hi === null || !Number.isFinite(lo) || !Number.isFinite(hi) || Math.abs(hi - lo) < 1e-6) { flush(); return; }
          run.push({ xa: X(m.iv[i][0]), xb: X(m.iv[i][1]), lo: Math.min(lo, hi), hi: Math.max(lo, hi) });
        });
        flush();
        return d ? `<path d="${d}" fill="${s.color}" fill-opacity="0.16" stroke="none"/>` : "";
      }).join("") : "";
      const paths = bandSvg + vis.map((s) => {
        let d = "", pen = false;
        s.cost.forEach((v, i) => {
          if (v === null || !Number.isFinite(v)) { pen = false; return; }
          const xa = X(m.iv[i][0]), xb = X(m.iv[i][1]);
          d += `${pen ? "L" : "M"}${xa.toFixed(1)},${Y(v).toFixed(1)}L${xb.toFixed(1)},${Y(v).toFixed(1)}`; pen = true;
        });
        return d ? `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2.2" ${s.dash ? `stroke-dasharray="${s.dash}"` : ""} stroke-linejoin="round"/>` : "";
      }).join("");
      const nowX = m.nowIdx >= 0 ? `<line x1="${X(m.iv[m.nowIdx][0])}" x2="${X(m.iv[m.nowIdx][0])}" y1="${T}" y2="${H - B}" class="nw"/><text x="${Math.min(X(m.iv[m.nowIdx][0]) + 3, W - 30)}" y="${T + 12}" class="ax">now</text>` : "";
      this._scale = { X, Y, y0, y1 };
      return `<svg viewBox="0 0 ${W} ${H}" class="chart" role="img" aria-label="Delivered heat cost per kWh over time for each heater; lower is cheaper">${grid}${zero}${ticks}${paths}${nowX}<line class="cur" id="cur" x1="0" x2="0" y1="${T}" y2="${H - B}"/></svg>`;
    }

    _bandsOn() { try { return localStorage.getItem(STORE_BANDS) !== "0"; } catch (e) { return true; } }

    _readout(m, i) {
      const r = m.iv[i];
      if (!r) return "";
      const temp = m.temps[i];
      const b = m.basis[i];
      const head = `<b>${this._fmt(r[0], true)}–${this._fmt(r[1])}</b> · price ${eur(r[2])} ct/kWh · ` +
        (temp === null || temp === undefined ? "temp unknown" : `${Number(temp).toFixed(1)} °C${b === "current" ? " (current)" : b === "current+forecast" ? " (current→forecast)" : ""}`);
      const rows = m.series.filter((s) => !s.hidden).map((s) => {
        const c = s.cost[i];
        const cop = s.cop && s.cop[i] !== null && s.cop[i] !== undefined ? (s.kind === "heat_pump" ? ` · COP ${Number(s.cop[i]).toFixed(2)}` : ` · η ${Number(s.cop[i]).toFixed(2)}`) : "";
        const range = c !== null && c !== undefined && s.low[i] !== null && Math.abs(s.high[i] - s.low[i]) > 1e-6 ? ` (${eur(s.low[i])}–${eur(s.high[i])})` : "";
        return `<div class="rd"><span class="sw" style="background:${s.color}"></span><span class="nm">${esc(s.label)}</span><span class="vl">${c === null || c === undefined ? "unknown" : eur(c) + range}${cop}</span></div>`;
      }).join("");
      return `<div class="rh">${head}</div>${rows}`;
    }

    _updateSelection() {
      const m = this._m, sc = this._scale;
      if (!m || !sc) return;
      const i = this._sel === undefined ? Math.max(m.nowIdx, 0) : this._sel;
      const cur = this.shadowRoot.getElementById("cur");
      if (cur) {
        const x = sc.X(m.iv[i][0]);
        cur.setAttribute("x1", x); cur.setAttribute("x2", x);
        cur.style.display = "block";
      }
      const ro = this.shadowRoot.getElementById("readout");
      if (ro) ro.innerHTML = this._readout(m, i);
    }

    _why(a, m) {
      const t = a.temperature || {};
      const sources = [
        `Electricity: ${esc(a.forecast_entity)} (all-in buy price, ${esc(a.forecast_unit)}), updated ${esc(a.forecast_updated_at)}; cross-check ${esc(a.crosscheck)}.`,
        (() => {
          const c = t.current_source || {};
          if (!c.entity) return "Current outdoor reading: no outdoor sensor configured.";
          const kind = c.platform === "template" ? "a template helper, not a physical sensor" : c.platform ? `platform ${esc(c.platform)}` : "source type unknown";
          const link = c.matches_weather_current === true ? `; its value equals ${esc(c.weather_entity)}'s current temperature, so it appears weather-derived (template body not inspected)` : c.matches_weather_current === false ? `; it differs from ${esc(c.weather_entity)}'s current temperature` : "";
          return `Current outdoor reading (only bridges now→first forecast hour): ${esc(c.entity)}, ${kind}${link}.`;
        })(),
        `Temperature: ${esc(t.entity || "no weather entity")} hourly forecast${t.fetched_at ? ", fetched " + esc(t.fetched_at) : ""}${t.status !== "ok" ? " — " + esc(friendly(t.reason)) : ""}; interpolated to quarter hours, no value held into the future.`,
      ];
      const devs = m.series.map((s) => `<li><b>${esc(s.label)}</b>: ${esc(s.coverage)}. ${s.override ? "Browser-only override; not verified." : esc(s.assumption || "")}${s.reason ? " " + esc(friendly(s.reason)) : ""}</li>`).join("");
      const gas = a.gas && a.gas.status === "estimate" ? `<li>Gas ${eur(a.gas.price)} ct/kWh fixed all-in ÷ η ${esc(a.gas.efficiency)} (HHV, assumed).${(a.gas.warnings || []).map((w) => " " + esc(w) + ".").join("")}</li>` : "";
      const ctl = a.control || {};
      return `<details class="why"${this._whyOpen ? " open" : ""}><summary>Why / assumptions</summary>
        <ul class="sm">${(a.assumptions || []).map((x) => `<li>${esc(x)}</li>`).join("")}${gas}${devs}<li>${sources.join("</li><li>")}</li></ul>
        <p class="sm"><b>Actual control:</b> ${esc(ctl.source_selection_mode || "unknown")} — ${esc(ctl.note || "")}</p>
        ${this._settings(m)}</details>`;
    }

    _settings(m) {
      const models = readJson(STORE_MODELS, {});
      const rows = m.series.map((s) => {
        const o = models[s.id] || {};
        const kind = o.kind || s.kind;
        const factor = Object.prototype.hasOwnProperty.call(o, "factor") ? o.factor : "";
        return `<div class="device-settings"><b>${esc(s.label)}</b><label>Type<select data-entity="${esc(s.id)}" data-field="kind">${["unknown", "gas", "heat_pump", "electric_resistance"].map((k) => `<option value="${k}" ${k === kind ? "selected" : ""}>${k.replace(/_/g, " ")}</option>`).join("")}</select></label><label>COP / efficiency<input data-entity="${esc(s.id)}" data-field="factor" type="number" min="0.01" step="0.01" value="${esc(factor)}"></label></div>`;
      }).join("");
      return `<p class="sm"><b>Preview settings (this browser only)</b> — a constant COP/efficiency overrides the curve for that heater in this graph. They never change heating control.</p>${rows}<button data-reset>Reset preview settings</button>`;
    }

    _render() {
      if (!this.shadowRoot || !this._config) return;
      const st = this._hass && this._hass.states[this._config.entity];
      const style = `<style>
        :host{display:block;min-width:0} ha-card{padding:12px;overflow:hidden;overflow-wrap:anywhere;box-sizing:border-box}
        h3{margin:0 0 2px;font-size:1.05rem} .sm{font-size:.78em;opacity:.8;margin:3px 0} p{margin:4px 0}
        .sum{margin:6px 0 2px;font-size:.95em} .sum b{font-size:1.05em}
        .chip{display:inline-block;font-size:.72em;border:1px solid var(--divider-color,#888);border-radius:10px;padding:1px 7px;margin:2px 4px 2px 0}
        .leg{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}
        .leg button{display:inline-flex;align-items:center;gap:6px;min-height:44px;padding:4px 10px;border:1px solid var(--divider-color,#888);border-radius:22px;background:transparent;color:inherit;font:inherit;font-size:.82em;cursor:pointer;max-width:100%}
        .leg button[aria-pressed=false]{opacity:.45;text-decoration:line-through}
        .sw{display:inline-block;width:12px;height:12px;border-radius:3px;flex:none}
        .chart{width:100%;height:auto;display:block;color:var(--primary-text-color);touch-action:pan-y;user-select:none;-webkit-user-select:none}
        .gr{stroke:var(--divider-color,#bbb);stroke-width:.6} .zr{stroke:currentColor;opacity:.4;stroke-width:.8} .ax{font-size:13px;fill:currentColor;opacity:.85}
        .nw{stroke:currentColor;stroke-width:1.2;stroke-dasharray:3 3;opacity:.7} .cur{stroke:currentColor;stroke-width:1.5;display:none}
        #readout{border:1px solid var(--divider-color,#ccc);border-radius:8px;padding:6px 8px;margin:6px 0;min-height:3em;font-size:.85em}
        .rh{margin-bottom:4px} .rd{display:flex;align-items:center;gap:6px;padding:1px 0;min-width:0} .nm{flex:1 1 auto;min-width:0} .vl{flex:none;text-align:right;white-space:nowrap}
        @media(max-width:420px){.rd{flex-wrap:wrap}.vl{margin-left:18px;white-space:normal;text-align:left}}
        details{margin-top:6px} summary{min-height:44px;display:flex;align-items:center;cursor:pointer}
        .warn{padding:8px;border:1px solid var(--warning-color,#f9a825);border-radius:6px;margin:8px 0;font-size:.88em}
        .device-settings{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:6px;margin:6px 0;font-size:.85em}
        input,select,button{min-height:44px;max-width:100%;box-sizing:border-box} ul{padding-left:18px;margin:4px 0}
      </style>`;
      if (!st) {
        this.shadowRoot.innerHTML = `${style}<ha-card><h3>Heating cost outlook</h3><div class="warn">Outlook sensor ${esc(this._config.entity)} not found.</div></ha-card>`;
        return;
      }
      const a = st.attributes || {};
      const now = this._nowTs();
      const stale = a.valid_until && Date.parse(a.valid_until) < now * 1000;
      const m = !stale && st.state !== "unavailable" && st.state !== "unknown" ? this._model(a, now) : null;
      this._m = m;
      if (!m || !m.series.length) {
        const why = stale ? "Published forecast is stale; costs hidden." : friendly(a.reason) || "The sensor reports no data.";
        this.shadowRoot.innerHTML = `${style}<ha-card><h3>Heating cost outlook</h3><div class="warn"><b>No outlook available.</b> ${esc(why)}</div></ha-card>`;
        return;
      }
      if (this._sel === undefined || this._sel >= m.n) this._sel = Math.max(m.nowIdx, 0);
      const sum = this._summary(m);
      let summary;
      if (sum.cheapest) {
        const g = m.series.find((s) => s.kind === "gas" && s.cost[sum.i] !== null);
        summary = `Cheapest now: <b>${esc(sum.cheapest.s.label)}</b> ${eur(sum.cheapest.c)} ct/kWh` +
          (sum.cheapest.s.coverage ? ` <span class="sm">(${esc(sum.cheapest.s.coverage)})</span>` : "") +
          (g && g !== sum.cheapest.s ? ` · Gas ${eur(g.cost[sum.i])}` : "");
      } else summary = "No heater has a known cost right now.";
      const chips = [];
      if (sum.preferred) {
        const p = sum.preferred;
        if (p.source === "gas" && p.reason === "gas_wins_tie_or_overlap") chips.push(`Gas preferred — near-tie: gas wins (${esc(p.s.label)})`);
        else if (p.source === "electric") chips.push(`Electric preferred — clearly cheaper (${esc(p.s.label)})`);
      } else if (sum.overlap) chips.push("≈ within uncertainty of next");
      const unk = m.series.filter((s) => s.unknown && s.known);
      if (unk.length) chips.push(`${unk.map((s) => esc(s.label)).join(", ")}: COP unknown for ${Math.max(...unk.map((s) => s.unknown))} intervals`);
      m.series.filter((s) => !s.known).forEach((s) => chips.push(`${esc(s.label)}: ${esc(friendly(s.reason) || "no cost")}`));
      const groups = {};
      m.series.filter((s) => s.known).forEach((s) => { (groups[s.cost.map((v) => (v === null ? "n" : v.toFixed(5))).join(",")] = groups[s.cost.map((v) => (v === null ? "n" : v.toFixed(5))).join(",")] || []).push(s); });
      Object.values(groups).filter((g) => g.length > 1).forEach((g) => chips.push(`${g.map((s) => esc(s.label)).join(", ")}: identical cost (same assumed curve), lines overlap`));
      if (a.unknown_intervals) chips.push(`${esc(a.unknown_intervals)} interval(s) without price`);
      if (!a.tomorrow_published) chips.push("tomorrow's prices not published");
      const legend = m.series.map((s) => `<button type="button" data-toggle="${esc(s.id)}" aria-pressed="${s.hidden ? "false" : "true"}" title="${esc(s.coverage)}"><span class="sw" style="background:${s.color}${s.dash ? ";background:repeating-linear-gradient(90deg," + s.color + " 0 4px,transparent 4px 7px)" : ""}"></span>${esc(s.label)}</button>`).join("");
      this.shadowRoot.innerHTML = `${style}<ha-card><h3>Heating cost outlook</h3>
        <div class="sm">Delivered heat, ct/kWh — lower is cheaper. Informational; controls nothing. Rooms differ: not interchangeable.</div>
        <div class="sum">${summary}</div>${chips.map((c) => `<span class="chip">${c}</span>`).join("")}
        <div class="leg">${legend}<button type="button" data-bands aria-pressed="${this._bandsOn() ? "true" : "false"}" title="Shaded ranges: gas price bounds, heat-pump COP uncertainty">± ranges</button></div>${this._chart(m)}<div id="readout" aria-live="polite"></div>${this._why(a, m)}</ha-card>`;
      this._updateSelection();
    }
  }

  // extra_js runs before the frontend installs its scoped custom-element registry; an
  // element defined that early is invisible to Lovelace ("Configuration error"). Wait until
  // the frontend has registered its own elements, then define the card.
  const define = (attempt) => {
    if (customElements.get("heating-control-outlook-card")) return;
    if (customElements.get("ha-card") && customElements.get("hui-view")) {
      customElements.define("heating-control-outlook-card", HeatingControlOutlookCard);
    } else if (attempt < 600) {
      setTimeout(() => define(attempt + 1), 100);
    }
  };
  define(0);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "heating-control-outlook-card",
    name: "Heating Control outlook",
    description: "Delivered-heat cost graph for all heaters (informational)",
  });
})();

(() => {
 const esc = v => String(v ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 class ResponsiveGrid extends HTMLElement {
  setConfig(c){this.c=c;if(!this.shadowRoot)this.attachShadow({mode:'open'});this.build();}
  async build(){const h=await window.loadCardHelpers();this.shadowRoot.innerHTML='<style>:host{display:block;min-width:0}.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}.grid>*{min-width:0}@media(max-width:1100px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:650px){.grid{grid-template-columns:minmax(0,1fr)}}</style><div class="grid"></div>';this.cards=(this.c.cards||[]).map(c=>h.createCardElement(c));for(const c of this.cards){if(this.h)c.hass=this.h;this.shadowRoot.querySelector('.grid').append(c);}}
  set hass(h){this.h=h;for(const c of this.cards||[])c.hass=h;}getCardSize(){return 5;}
 }
 class ScheduleCard extends HTMLElement {
  setConfig(c){this.c=c;if(!this.shadowRoot)this.attachShadow({mode:'open'});this.build();}
  async build(){const h=await window.loadCardHelpers(), c=this.c, rows=(c.entities||[]).filter(x=>x.type==='text');const list=rs=>rs.map(x=>'<div><dt>'+esc(x.name)+'</dt><dd>'+esc(x.text)+'</dd></div>').join('');this.shadowRoot.innerHTML='<style>:host{display:block;min-width:0}ha-card{overflow:hidden;padding:16px;box-sizing:border-box}h3{margin:0 0 8px;white-space:normal;overflow-wrap:anywhere;font-size:1.05rem}dl{margin:0}dl div{display:grid;grid-template-columns:85px minmax(0,1fr);gap:8px;margin:9px 0}dt{opacity:.7}dd{margin:0;white-space:normal;overflow-wrap:anywhere}summary{min-height:44px;display:flex;align-items:center;cursor:pointer}details{margin-top:8px}.toggle{min-height:48px}</style><ha-card><h3>'+esc(c.title)+'</h3><div class="toggle"></div><dl>'+list(rows.filter(x=>['Time','Status','Mode'].includes(x.name)))+'</dl><details><summary>Band, presence and devices</summary><dl>'+list(rows.filter(x=>!['Time','Status','Mode'].includes(x.name)))+'</dl></details></ha-card>';this.toggle=h.createCardElement({type:'entities',entities:c.entities.filter(x=>!x.type),show_header_toggle:false});if(this.h)this.toggle.hass=this.h;this.shadowRoot.querySelector('.toggle').append(this.toggle);}
  set hass(h){this.h=h;if(this.toggle)this.toggle.hass=h;}getCardSize(){return 5;}
 }
 const define=()=>{if(!customElements.get('ha-card'))return setTimeout(define,100);for(const [n,c] of [['heating-control-responsive-grid',ResponsiveGrid],['heating-control-schedule-card',ScheduleCard]])if(!customElements.get(n))customElements.define(n,c)};define();
})();

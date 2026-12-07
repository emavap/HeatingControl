// Node checks for the shared-graph outlook card. Usage: node outlook_graph.cjs <attrs.json> <now-epoch>
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const attrs = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const NOW = Number(process.argv[3]);
const registry = new Map();
let store = {};
const els = {};
class El { constructor() { this.innerHTML = ""; this.style = {}; this.attrs = {}; } setAttribute(k, v) { this.attrs[k] = v; } }
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: "", addEventListener() {}, getElementById: (id) => (els[id] = els[id] || new El()) }; return this.shadowRoot; }
}
const context = {
  HTMLElement, window: { customCards: [] }, console, Intl, Date, setTimeout: () => {}, setInterval: () => {}, clearInterval: () => {},
  customElements: { get: (n) => registry.get(n) || (["ha-card", "hui-view"].includes(n) ? true : undefined), define: (n, c) => registry.set(n, c) },
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; }, removeItem: (k) => { delete store[k]; } },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync("custom_components/heating_control/frontend/outlook-card.js", "utf8"), context);
const Card = registry.get("heating-control-outlook-card");
const mk = (a) => {
  const c = new Card();
  c.setConfig({ entity: "sensor.x" });
  c._nowTs = () => NOW;
  c._hass = { config: { time_zone: "Europe/Brussels" }, states: { "sensor.x": { state: a.status, attributes: a } } };
  return c;
};
const clone = (o) => JSON.parse(JSON.stringify(o));

// 1. one model/graph with all five heaters on one axis, per-interval COP, no NaN
let c = mk(attrs);
const m = c._model(attrs, NOW);
assert.strictEqual(m.series.length, 5, "all five heaters in one graph");
const hp = m.series.filter((s) => s.kind === "heat_pump");
assert.strictEqual(hp.length, 3);
assert(new Set(hp[0].cop.filter((v) => v !== null).map((v) => v.toFixed(2))).size > 1, "COP changes with temperature across intervals");
const svg = c._chart(m);
assert(!/NaN|undefined|Infinity/.test(svg), "no NaN in svg");
const lines = (h) => (h.match(/stroke-width="2.2"/g) || []).length, bandsN = (h) => (h.match(/fill-opacity="0.16"/g) || []).length;
assert.strictEqual(lines(svg), 5, "five lines on one chart");
assert.strictEqual(bandsN(svg), 4, "bands: gas price bounds + 3 heat-pump COP bands (resistance has none)");
const gasS = m.series.find((s) => s.kind === "gas");
assert(gasS.low.some((v, i) => v !== null && v < gasS.high[i]), "gas band uses the external price_min/price_max, not a point value");
m.series.forEach((s) => s.cost.forEach((v, i) => { if (v !== null) assert(s.low[i] <= v + 1e-9 && v <= s.high[i] + 1e-9, "ordered band " + s.id); }));
store["heating-outlook-bands"] = "0";
assert.strictEqual(bandsN(c._chart(c._model(attrs, NOW))), 0, "ranges toggle hides bands");
assert.strictEqual(lines(c._chart(c._model(attrs, NOW))), 5);
delete store["heating-outlook-bands"];
assert.strictEqual((svg.match(/<svg /g) || []).length, 1, "ONE chart");

// 2. hide a heater -> line removed, others stay; persisted per browser
store["heating-outlook-hidden"] = JSON.stringify([hp[0].id]);
const m2 = c._model(attrs, NOW);
assert.strictEqual(lines(c._chart(m2)), 4);
store = {};

// 3. readout at selected time shows price, forecast temperature, COP and every visible cost
const i = Math.min(10, m.n - 1);
const ro = c._readout(m, i);
assert(ro.includes("°C") && ro.includes("COP") && ro.includes("price"));
m.series.forEach((s) => assert(ro.includes(s.label.replace(/&/g, "&amp;")) || ro.includes(s.label)));

// 4. compact summary: cheapest qualified heater + coverage; overlap flag
const sum = c._summary(m);
assert(sum.cheapest && sum.cheapest.s.coverage);
const sorted = sum.rows.map((r) => r.c);
assert.deepStrictEqual(sorted, [...sorted].sort((x, y) => x - y));

// 5. unknown COP intervals break the heat-pump line but gas/resistance stay visible
const b = clone(attrs); b.valid_until = new Date((NOW + 7200) * 1000).toISOString();
b.devices.forEach((d) => { if (d.heat_source === "heat_pump") { d.cop = d.cop.map((v, k) => (k > 20 ? null : v)); d.costs = d.costs.map((v, k) => (k > 20 ? null : v)); } });
const c3 = mk(b), m3 = c3._model(b, NOW);
assert(m3.series.find((s) => s.kind === "heat_pump").unknown > 0);
assert(m3.series.find((s) => s.kind === "gas").known === m3.n);
c3._render();
assert(/COP unknown/.test(c3.shadowRoot.innerHTML) && c3.shadowRoot.innerHTML.includes("Why / assumptions"));

// 6. browser-only preview override changes only that browser's graph
store["heating-preview-models"] = JSON.stringify({ [hp[0].id]: { factor: "4", kind: "heat_pump" } });
const m4 = c._model(attrs, NOW);
assert(m4.series.find((s) => s.id === hp[0].id).override);
assert(m4.series.find((s) => s.id === hp[0].id).cop.every((v) => v === 4));
store["heating-preview-models"] = "null";
assert.doesNotThrow(() => c._model(attrs, NOW));
store = {};

// 7. unavailable/stale/escape: never throws, no markup injection
const bad = clone(attrs); bad.valid_until = new Date((NOW + 7200) * 1000).toISOString(); bad.devices[0].label = '<img src=x onerror=1>';
const c5 = mk(bad); c5._render();
assert(!c5.shadowRoot.innerHTML.includes("<img"));
const none = clone(attrs); none.status = "unavailable"; none.intervals = []; none.reason = "forecast_stale";
const c6 = mk(none); c6._render();
assert(c6.shadowRoot.innerHTML.includes("stale"));

// 8. reasonable size: no verbose per-device cards
c._render();
const html = c.shadowRoot.innerHTML;
assert((html.match(/<svg /g) || []).length === 1 && !/Preview assumptions/.test(html.split("Why / assumptions")[0]));
const prov = clone(attrs); prov.valid_until = new Date((NOW + 7200) * 1000).toISOString();
prov.temperature.current_source = { entity: "sensor.outdoor_temperature", platform: "template", weather_entity: "weather.forecast_home", matches_weather_current: true };
const c7 = mk(prov); c7._render();
assert(/template helper, not a physical sensor/.test(c7.shadowRoot.innerHTML) && /appears weather-derived/.test(c7.shadowRoot.innerHTML), "provenance label");
console.log("outlook graph checks passed (" + m.n + " intervals, " + m.series.length + " heaters)");

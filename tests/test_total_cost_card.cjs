const fs=require('fs');const vm=require('vm');const assert=require('assert');

// Minimal fake DOM sufficient for render and interaction assertions.
function fakeElement(id){return {id,textContent:"",value:"",_children:[],style:{},
  append(c){this._children.push(c);},
  set onclick(fn){this._onclick=fn;},get onclick(){return this._onclick;}};}
class FakeHTMLElement{constructor(){this._els={};this.shadowRoot=null;}
  attachShadow(){const els=this._els;const sh={_html:"",
    set innerHTML(v){this._html=v;},get innerHTML(){return this._html;},
    getElementById(id){if(!els[id])els[id]=fakeElement(id);return els[id];}};
    this.shadowRoot=sh;return sh;}
  dispatchEvent(){return true;}}
class FakeCustomEvent{constructor(type,init){this.type=type;this.detail=init&&init.detail;}}

let Card;vm.runInNewContext(fs.readFileSync('custom_components/heating_control/frontend/total-cost-card.js','utf8'),
 {HTMLElement:FakeHTMLElement,customElements:{define:(n,c)=>Card=c},
  CustomEvent:FakeCustomEvent,document:{createElement:()=>fakeElement(null)}});

const config={entity:'sensor.test'};
assert.strictEqual(Card.summary({states:{}},config).gas,'—');
function summary(reason,model={},extra={}) {return Card.summary({states:{'sensor.test':{attributes:{source_selection:{source:{selected_source:'gas',reason,schedule_total_cost:model,...extra}}}}}},config);}
let s=summary('hold_dwell:total_electric_clearly_cheaper',{mode:'active',gas_total_eur_h:[.5,.7],electric_total_eur_h:[.1,.2],savings_eur_h:[.3,.6],savings_percent:60,electricity_price_eur_kwh:.23456,break_even_electricity_eur_kwh:.34567});
assert.strictEqual(s.badge,'waiting');assert.strictEqual(s.source,'gas');assert.strictEqual(s.gas,'0.50–0.70');assert.strictEqual(s.price,'23.5');assert.strictEqual(s.threshold,'34.6');
assert.strictEqual(summary('very_cold_gas_guard').badge,'very cold');
assert.strictEqual(summary('confirmed_manual_hold').badge,'by hand');
assert.strictEqual(summary('total_gas_uncertainty_or_near_tie').badge,'about the same');
assert.strictEqual(summary('total_electric_clearly_cheaper',{}, {pending_confirmation:['gas']}).badge,'waiting');
assert.strictEqual(summary('missing',{gas_total_eur_h:[null,null]}).gas,'—');
assert.strictEqual(summary('zero',{gas_total_eur_h:[0,0]}).gas,'0.00');
console.log('10 total-cost frontend formatting/reason assertions passed');
// Active relative heat-ratio policy: numeric card shows delivered heat costs, ratio,
// allowed ratio, counted zones, threshold and the heuristic label; no fabricated €/h.
const rr = {mode:'active', electric_heat_eur_kwh:.08417, gas_heat_eur_kwh:.14,
  current_ratio:.6012, allowed_ratio:1.5, counted_zones:2,
  electricity_tariff_threshold_eur_kwh:.42, allowed_ratios:[1.5,1.25,1.0],
  label:'user-tuned relative heat-ratio heuristic, not measured physical optimization'};
s=summary('relative_electric_clearly_cheaper',{gas_total_eur_h:[null,null]},
  {relative_heat_ratio:rr});
assert.strictEqual(s.badge,'cheaper');
assert.strictEqual(s.ratio.active,true);
assert.strictEqual(s.ratio.electricHeat,'8.4');
assert.strictEqual(s.ratio.gasHeat,'14.0');
assert.strictEqual(s.ratio.current,'0.60');
assert.strictEqual(s.ratio.allowed,'1.50');
assert.strictEqual(s.ratio.zones,2);
assert.strictEqual(s.ratio.threshold,'42.0');
assert.strictEqual(JSON.stringify(s.ratio.rows),JSON.stringify(['1.50','1.25','1.00']));
assert(s.ratio.label.includes('not a measurement'));
assert.strictEqual(s.gas,'—');
assert.strictEqual(s.savings,'—');
assert.strictEqual(summary('relative_gas_near_tie_or_cheaper',{}, {relative_heat_ratio:rr}).badge,'about the same');
assert.strictEqual(summary('no_eligible_zone_request',{}, {relative_heat_ratio:rr}).badge,'no room asks');
// Relative mode must not reuse physical diagnostics/mode.
assert.strictEqual(summary('relative_electric_clearly_cheaper',{}, {relative_heat_ratio:rr}).mode,'price rule');
assert.strictEqual(summary('relative_electric_clearly_cheaper',{missing:['physical_warning']}, {relative_heat_ratio:rr}).missing.length,0);
console.log('10 relative heat-ratio frontend assertions passed');
const heat={should_be_active:true,hvac_mode:'heat'};
const profile={'climate.gas':heat,'climate.room':heat};
const metadata={gas_entity:'climate.gas',electric_entities:['climate.room']};
// Shadow diagnostics with no assumptions must never turn gas into a room chip.
s=summary('missing',{electric_schedule_profile:profile,profile_metadata:metadata});
assert.strictEqual(JSON.stringify(s.rooms),JSON.stringify(['room']));
// Authoritative adapter scope survives incomplete/error model diagnostics.
s=summary('total_cost_missing_calibration',{profiles:{electric:profile}}, {profile_metadata:metadata});
assert.strictEqual(JSON.stringify(s.rooms),JSON.stringify(['room']));
// Old/partial payload with no reliable identities: omit chips, do not guess.
s=summary('fallback',{profiles:{electric:profile}});
assert.strictEqual(s.rooms.length,0);
console.log('3 shadow/fallback gas-exclusion assertions passed');

// Render + interaction assertions (fake DOM).
function relativeHass(entryId){
  return {states:{'sensor.test':{attributes:{entry_id:entryId,
    source_selection:{source:{selected_source:'electric',
      reason:'relative_electric_clearly_cheaper',reason_text:'electric heating is cheap enough',
      schedule_total_cost:{},
      relative_heat_ratio:rr}}}}}};
}
const inst=new Card();
inst.setConfig({entity:'sensor.test',entry_id:'entry-abc'});
const renderCalls=[];
const renderHass=relativeHass('entry-abc');
renderHass.callService=(d,s,data)=>{renderCalls.push([d,s,data]);return Promise.resolve();};
inst.hass=renderHass;
const root=inst.shadowRoot;
// Physical block fully hidden, ratio block shown in relative mode.
assert.strictEqual(root.getElementById('physical').style.display,'none');
assert.strictEqual(root.getElementById('ratio').style.display,'block');
assert.strictEqual(root.getElementById('mode').textContent,'price rule');
// Actual controlling reason is shown prominently (not only inside <details>).
assert.strictEqual(root.getElementById('reasonline').textContent,'Electric heating is cheap enough.');
// Editable inputs pre-filled from allowed_ratios.
assert.strictEqual(root.getElementById('rT0').value,'1.5');
assert.strictEqual(root.getElementById('rT1').value,'1.25');
assert.strictEqual(root.getElementById('rT2').value,'1');
// Save interaction: valid input calls the service with entry_id and preserves scope.
root.getElementById('rT0').value='1.4';
root.getElementById('rT1').value='1.2';
root.getElementById('rT2').value='1.0';
root.getElementById('save').onclick();
assert.strictEqual(renderCalls.length,1);
assert.deepStrictEqual(renderCalls[0][0],'heating_control');
assert.deepStrictEqual(renderCalls[0][1],'set_relative_heat_ratio');
assert.strictEqual(JSON.stringify(renderCalls[0][2]),JSON.stringify({entry_id:'entry-abc',allowed_ratios:[1.4,1.2,1.0]}));
// Invalid (nonincreasing) input: no service call, error shown.
renderCalls.length=0;
root.getElementById('rT0').value='1.0';
root.getElementById('rT1').value='1.3';
root.getElementById('rT2').value='1.0';
root.getElementById('save').onclick();
assert.strictEqual(renderCalls.length,0);
assert(root.getElementById('rSaveMsg').textContent.startsWith('Error:'));
// Missing entry_id (config + attributes absent): save shows an error, no call.
const noId=new Card();noId.setConfig({entity:'sensor.test'});
const noIdHass=relativeHass();delete noIdHass.states['sensor.test'].attributes.entry_id;
noIdHass.callService=(d,s,data)=>{renderCalls.push([d,s,data]);return Promise.resolve();};
noIdHass.states['sensor.test'].attributes.source_selection.source.selected_source='gas';
noIdHass.states['sensor.test'].attributes.source_selection.source.reason='relative_gas_near_tie_or_cheaper';
noId.hass=noIdHass;
renderCalls.length=0;
noId.shadowRoot.getElementById('rT0').value='1.4';
noId.shadowRoot.getElementById('rT1').value='1.2';
noId.shadowRoot.getElementById('rT2').value='1.0';
noId.shadowRoot.getElementById('save').onclick();
assert.strictEqual(renderCalls.length,0);
assert(noId.shadowRoot.getElementById('rSaveMsg').textContent.startsWith('Error:'));
// Pure parser validation.
assert.strictEqual(JSON.stringify(Card.parseRatios(['1.4','1.2','1.0'])),JSON.stringify({allowed_ratios:[1.4,1.2,1.0]}));
assert(Card.parseRatios(['1.0','1.3','1.0']).error.includes('higher limit'));
assert(Card.parseRatios(['0','1','1']).error.includes('more than 0'));
assert(Card.parseRatios(['1','2']).error.includes('three'));
// Physical (non-relative) render keeps the physical block and hides the ratio table.
const phys=new Card();phys.setConfig({entity:'sensor.test',entry_id:'entry-abc'});
phys.hass={states:{'sensor.test':{attributes:{entry_id:'entry-abc',
  source_selection:{source:{selected_source:'gas',reason:'gas_near_tie_or_cheaper',
    schedule_total_cost:{mode:'off',gas_total_eur_h:[.5,.7]},
    relative_heat_ratio:{}}}}}}};
assert.strictEqual(phys.shadowRoot.getElementById('physical').style.display,'block');
assert.strictEqual(phys.shadowRoot.getElementById('ratio').style.display,'none');
console.log('render/interaction assertions passed');
// A state update must not wipe values being typed, and still follows stored values.
const typing=new Card();typing.setConfig({entity:'sensor.test',entry_id:'entry-abc'});
typing.hass=relativeHass('entry-abc');
typing.shadowRoot.getElementById('rT0').value='1.45';
typing.hass=relativeHass('entry-abc');
assert.strictEqual(typing.shadowRoot.getElementById('rT0').value,'1.45');
assert.strictEqual(typing.shadowRoot.getElementById('rT1').value,'1.25');
const changed=relativeHass('entry-abc');
changed.states['sensor.test'].attributes.source_selection.source.relative_heat_ratio={...rr,allowed_ratios:[1.45,1.3,1.0]};
typing.hass=changed;
assert.strictEqual(typing.shadowRoot.getElementById('rT0').value,'1.45');
assert.strictEqual(typing.shadowRoot.getElementById('rT1').value,'1.3');
console.log('typed ratio values survive state updates');
// Nothing to compare: every "—" has its reason in words, and no code is shown.
// The technical name is only in the folded details.
const shown=c=>Object.entries(c._els).filter(([id])=>id!=='reason').map(([,e])=>e.textContent).join(' | ');
const empty=(extra,states={})=>{const c=new Card();c.setConfig({entity:'sensor.test',entry_id:'e'});
  c.hass={states:{...states,'sensor.test':{attributes:{source_selection:{source:{selected_source:'gas',
    reason:'relative_ratio_missing_inputs',reason_text:'a price is missing or too old, so gas is the safe choice',
    relative_heat_ratio:{mode:'active',allowed_ratios:[1.5,1.25,1],...extra}}}}}}};return c;};
assert(shown(empty({counted_zones:0})).includes('no electric room asks for heat'));
const priced=shown(empty({counted_zones:1,missing:['electric_cost_estimate:climate.x_y']},
  {'climate.x_y':{attributes:{friendly_name:'Living'}}}));
assert(priced.includes('the electricity price is missing or too old for Living'));
for(const text of [priced,shown(inst)]) assert(!/_|dimensionless|€\/kWh/.test(text),text);
assert(shown(inst).includes('0.60 × gas')&&shown(inst).includes('42.0 ct/kWh'));
console.log('plain words and reasons for empty values passed');

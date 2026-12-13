const fs=require('fs');const vm=require('vm');const assert=require('assert');
let Card;vm.runInNewContext(fs.readFileSync('custom_components/heating_control/frontend/total-cost-card.js','utf8'),
 {HTMLElement:class{},customElements:{define:(n,c)=>Card=c}});
const config={entity:'sensor.test'};
assert.strictEqual(Card.summary({states:{}},config).gas,'—');
function summary(reason,model={},extra={}) {return Card.summary({states:{'sensor.test':{attributes:{source_selection:{house18:{selected_source:'gas',reason,schedule_total_cost:model,...extra}}}}}},config);}
let s=summary('hold_dwell:total_electric_clearly_cheaper',{mode:'active',gas_total_eur_h:[.5,.7],electric_total_eur_h:[.1,.2],savings_eur_h:[.3,.6],savings_percent:60,electricity_price_eur_kwh:.23456,break_even_electricity_eur_kwh:.34567});
assert.strictEqual(s.badge,'waiting');assert.strictEqual(s.source,'gas');assert.strictEqual(s.gas,'0.50–0.70');assert.strictEqual(s.price,'0.235');assert.strictEqual(s.threshold,'0.346');
assert.strictEqual(summary('very_cold_gas_guard').badge,'cold guard');
assert.strictEqual(summary('confirmed_manual_hold').badge,'manual');
assert.strictEqual(summary('total_gas_uncertainty_or_near_tie').badge,'near tie');
assert.strictEqual(summary('total_electric_clearly_cheaper',{}, {pending_confirmation:['gas']}).badge,'waiting');
assert.strictEqual(summary('missing',{gas_total_eur_h:[null,null]}).gas,'—');
assert.strictEqual(summary('zero',{gas_total_eur_h:[0,0]}).gas,'0.00');
console.log('10 total-cost frontend formatting/reason assertions passed');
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

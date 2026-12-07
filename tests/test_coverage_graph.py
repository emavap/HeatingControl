import pytest
from custom_components.heating_control.coverage_graph import Topology

def graph():
    return Topology({
        'old': {'entity_id':'climate.g1','kind':'gas','zones':['living']},
        'new': {'entity_id':'climate.g2','kind':'gas','zones':['wing']},
        **{f'hp{i}': {'entity_id':f'climate.hp{i}','kind':'heat_pump','zones':['wing']} for i in range(7)}
    }, {'living':{},'wing':{'emitters_complete':True}}, {
        'radiator': {'entity_id':'climate.trv','zone':'wing','source':'new','isolation_verified':True}})

def test_independent_boilers_many_aircos():
    t=graph().validate()
    r=t.gas_demand({'living':True,'wing':False},{'climate.trv':'closed'})
    assert r['old']['retain_available'] and r['new']['retain_available']  # unverified hydraulics retains availability
    assert not r['old']['allow_new_enable']

def test_unavailable_valve_retains_gas_and_blocks_isolation():
    t=graph()
    assert t.gas_demand({'living':False,'wing':False},{})['new']['retain_available']
    assert not t.can_isolate_zone('wing',{'climate.trv':'heat'})
    assert t.can_isolate_zone('wing',{'climate.trv':'closed'})

def test_duplicate_owner_rejected():
    t=graph();t.sources['new']['entity_id']='climate.g1'
    with pytest.raises(ValueError,match='duplicate_actuator_owner'):t.validate()

def test_unknown_reference_rejected():
    t=graph();t.emitters['radiator']['source']='absent'
    with pytest.raises(ValueError,match='unknown_emitter_reference'):t.validate()

@pytest.mark.parametrize('collision',['emitter','source'])
def test_all_actuator_entities_unique(collision):
    t=graph()
    if collision=='emitter':t.emitters['duplicate']=dict(t.emitters['radiator'])
    else:t.emitters['radiator']['entity_id']='climate.g1'
    with pytest.raises(ValueError,match='duplicate_actuator_owner'):t.can_isolate_zone('wing',{'climate.trv':'closed'})

def test_commissioned_independent_circuits_only_idle_satisfied_wing():
    t=graph()
    for source in ('old','new'):
        t.sources[source].update(minimum_flow_verified=True,pump_overrun_verified=True,min_cycle_verified=True)
    r=t.gas_demand({'living':True,'wing':False},{'climate.trv':'closed'})
    assert r['old']['retain_available'] and not r['new']['retain_available']

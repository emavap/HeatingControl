"""Optional commissioned topology. Pure validation, never creates HA devices.

Generators cover zones; emitters belong to a zone and generator, not independent
boilers. Missing hydraulic/isolation feedback forbids economic shutdown.
"""
from dataclasses import dataclass

@dataclass(frozen=True)
class Topology:
    sources: dict
    zones: dict
    emitters: dict

    def validate(self):
        owners = set()
        for sid, source in self.sources.items():
            entity = source['entity_id']
            if entity in owners:
                raise ValueError('duplicate_actuator_owner')
            owners.add(entity)
            if source['kind'] not in ('gas', 'heat_pump', 'resistance'):
                raise ValueError('unknown_source_kind')
            if not set(source.get('zones', ())) <= self.zones.keys():
                raise ValueError('unknown_zone')
        for emitter in self.emitters.values():
            entity = emitter['entity_id']
            if entity in owners:
                raise ValueError('duplicate_actuator_owner')
            owners.add(entity)
            zone, source = emitter['zone'], emitter['source']
            if zone not in self.zones or source not in self.sources:
                raise ValueError('unknown_emitter_reference')
            if zone not in self.sources[source].get('zones', ()):
                raise ValueError('emitter_outside_circuit')
        return self

    def gas_demand(self, demand, feedback):
        """Independent circuits aggregate room need; no global winner.

        Unknown room/valve state retains gas availability. Actual valve opening
        is never inferred from HVAC heat mode. New boiler enable is prohibited
        without commissioned hydraulic and pump-overrun safeguards.
        """
        self.validate()
        result = {}
        for sid, source in self.sources.items():
            if source['kind'] != 'gas':
                continue
            zones = source.get('zones', ())
            uncertain = any(demand.get(z) is None for z in zones)
            emitters = [e for e in self.emitters.values() if e['source'] == sid]
            uncertain |= any(feedback.get(e['entity_id']) not in ('open', 'closed') for e in emitters)
            needed = uncertain or any(demand.get(z, False) for z in zones)
            safe = all(source.get(k) is True for k in ('minimum_flow_verified', 'pump_overrun_verified', 'min_cycle_verified'))
            result[sid] = {'retain_available': needed or not safe, 'allow_new_enable': needed and safe,
                           'reason': 'hydraulics_unverified' if not safe else 'zone_demand'}
        return result

    def can_isolate_zone(self, zone, feedback):
        self.validate()
        emitters = [e for e in self.emitters.values() if e['zone'] == zone]
        return bool(emitters) and self.zones[zone].get('emitters_complete') is True and all(
            e.get('isolation_verified') is True and feedback.get(e['entity_id']) == 'closed'
            for e in emitters)

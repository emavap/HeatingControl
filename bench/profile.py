"""Neutral device names: the integration gets them only through its options."""
GAS = 'climate.gas_boiler'
ROOMS = {'living': 'climate.living_heat_pump', 'master': 'climate.master_heat_pump',
         'office': 'climate.office_heat_pump', 'bathroom': 'climate.bathroom_heater'}
MEMBERS = frozenset((GAS, *ROOMS.values()))
PROFILE = {'source_gas_entity': GAS, 'source_electric_entities': list(ROOMS.values())}

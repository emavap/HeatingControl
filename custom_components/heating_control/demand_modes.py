"""Pure mode eligibility; no automatic cooling or device discovery."""
def eligible(source_kind, requested_mode, advertised_modes, cooling_verified=False):
    if requested_mode == 'cool':
        return source_kind == 'heat_pump' and cooling_verified is True and 'cool' in advertised_modes
    return requested_mode == 'heat' and 'heat' in advertised_modes

def validate_zone_modes(zone_modes):
    """Independent wings may differ; overlapping zone heating/cooling may not."""
    for modes in zone_modes.values():
        if 'heat' in modes and 'cool' in modes:
            raise ValueError('zone_heat_cool_conflict')
    return True

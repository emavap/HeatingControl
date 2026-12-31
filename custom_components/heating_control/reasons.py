"""The reason of the source decision in plain words, for people."""

HOLD = "no switch yet, to avoid switching back and forth"
WORDS = {
    "very_cold_gas_guard": "it is very cold, so the normal gas schedule applies",
    "relative_gas_near_tie_or_cheaper": "gas is cheaper or about the same",
    "gas_near_tie_or_cheaper": "gas is cheaper or about the same",
    "total_gas_uncertainty_or_near_tie": "gas is cheaper or about the same",
    "relative_electric_clearly_cheaper": "electric heating is cheap enough",
    "electric_clearly_cheaper": "electric heating is clearly cheaper",
    "total_electric_clearly_cheaper": "electric heating is clearly cheaper",
    "no_eligible_zone_request": "no electric room asks for heat",
    "no_electric_heat_demand": "no electric room asks for heat",
    "confirmed_manual_hold": "held by hand for a while",
    "weather_not_fresh_gas_safety": "the outdoor temperature is missing or too old, so gas is the safe choice",
    "relative_ratio_missing_inputs": "a price is missing or too old, so gas is the safe choice",
    "total_cost_missing_calibration": "a price or model value is missing, so gas is the safe choice",
    "gas_price_unavailable_gas_safety": "the gas price is missing, so gas is the safe choice",
    "electric_price_or_scope_unavailable_gas_safety": "the electricity price is missing, so gas is the safe choice",
    "electric_cost_invalid_gas_safety": "the electricity price is missing, so gas is the safe choice",
    "electric_type_unconfigured_gas_safety": "a heater has no heat type in the options, so gas is the safe choice",
    "electric_unavailable_gas_fallback": "an electric heater is offline, so gas takes over",
    "electric_unconfirmed_gas_fallback": "a heater did not confirm, so gas takes over for a while",
    "gas_type_unconfigured_keep_actual": "no gas thermostat is chosen in the options",
    "gas_unavailable_or_disabled_keep_actual": "the gas thermostat is offline or not automatic",
    "gas_schedule_not_heating_keep_actual": "the gas schedule asks for no heat",
    "cooling_legacy": "a schedule asks for cooling",
    "relative_ratio_invalid_configuration": "the price rule in the options is not valid, so gas is the safe choice",
    "relative_ratio_error": "the price rule could not be calculated, so gas is the safe choice",
    "relative_ratio_scope_invalid": "an electric heater is missing in the price rule, so gas is the safe choice",
    "relative_ratio_off": "the price rule is off",
    "total_cost_invalid_configuration": "the cost model in the options is not valid, so gas is the safe choice",
    "total_cost_error": "the cost model could not be calculated, so gas is the safe choice",
    "total_cost_scope_invalid": "a heater is missing in the cost model, so gas is the safe choice",
    "total_cost_off": "the cost model is off",
}


def describe(reason) -> str:
    reason = str(reason or "")
    held, _, rest = reason.partition(":") if reason.startswith("hold_") else ("", "", reason)
    words = WORDS.get(rest, rest.replace("_", " ")) or "no reason given"
    return f"{HOLD}; now {words}" if held else words

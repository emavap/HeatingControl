"""Validated, observe-only delivered-heat costs. No dispatch or service calls."""

from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Literal, TypedDict
from .gas_conversion import GasConversion

DEFAULT_GAS_PRICE = "sensor.gas_price"
DEFAULT_ELECTRICITY_PRICE = "sensor.electricity_planner_current_electricity_price"
SOURCES = ("heat_pump", "gas", "electric_resistance")


class DeviceEconomics(TypedDict, total=False):
    heat_source: Literal["heat_pump", "gas", "electric_resistance"]
    cop: float
    efficiency: float
    cop_source: str
    price_entity: str


def positive(value):
    """Reject booleans, NaN and infinity as well as nonpositive values."""
    if isinstance(value, bool):
        raise ValueError("invalid numeric value")
    number = float(value)
    if not isfinite(number) or number <= 0:
        raise ValueError("value must be finite and positive")
    return number


def normalize_device(value) -> DeviceEconomics:
    """Validate persisted fractional efficiency; never infer type from adapter/name."""
    if not isinstance(value, dict):
        raise ValueError("device_economics_must_be_mapping")
    source = value.get("heat_source")
    if source not in SOURCES:
        raise ValueError("heat source required")
    result = {"heat_source": source}
    if source == "heat_pump":
        result["cop"] = positive(value.get("cop"))
        provenance = value.get("cop_source", "user_estimate")
        if provenance not in (
            "user_estimate",
            "manufacturer",
            "midea_proxy_unverified",
        ):
            raise ValueError("invalid COP provenance")
        result["cop_source"] = provenance
    else:
        efficiency = positive(
            value.get("efficiency", 1 if source == "electric_resistance" else None)
        )
        if efficiency > 1:
            raise ValueError("efficiency must not exceed one (HHV basis for gas)")
        result["efficiency"] = efficiency
    if value.get("price_entity"):
        if not isinstance(value["price_entity"], str) or not value[
            "price_entity"
        ].startswith("sensor."):
            raise ValueError("price must be a sensor entity")
        result["price_entity"] = value["price_entity"]
    return result


def migrate_config(config):
    """Add empty economics without assigning legacy devices a fuel or changing control."""
    result = dict(config)
    result.setdefault("source_selection_mode", "legacy_temperature")
    result.setdefault("gas_conversion", {})
    result.setdefault("device_economics", {})
    result.setdefault("relative_heat_ratio", {})
    result.setdefault("price_policies", {DEFAULT_GAS_PRICE: {"mode": "fixed_declared"}})
    result.setdefault("gas_price_entity", DEFAULT_GAS_PRICE)
    result.setdefault("electricity_price_entity", DEFAULT_ELECTRICITY_PRICE)
    return result


def device_costs(config, states, now=None):
    """Compute separate estimates; unknown/stale/scoped inputs never become commands.

    Price timestamps use last_reported (HA supporting it), else last_updated.
    A constant tariff needs periodic reporting; no freshness bypass is assumed.
    """
    now = now or datetime.now(timezone.utc)
    results = {}
    for entity in config.get("climate_devices", []):
        result = {
            "status": "unavailable",
            "mode": "observe",
            "actuation_allowed": False,
        }
        results[entity] = result
        try:
            mapping = config.get("device_economics", {})
            if not isinstance(mapping, dict):
                raise ValueError("device_economics_must_be_mapping")
            raw = mapping.get(entity)
            if not raw:
                raise ValueError("unconfigured_heat_source")
            device = normalize_device(raw)
            source = device["heat_source"]
            gas = source == "gas"
            price_entity = device.get("price_entity") or config.get(
                "gas_price_entity" if gas else "electricity_price_entity",
                DEFAULT_GAS_PRICE if gas else DEFAULT_ELECTRICITY_PRICE,
            )
            result.update(device, price_entity=price_entity)
            state = states.get(price_entity)
            if state is None:
                raise ValueError("price_entity_missing")
            attrs = state.attributes
            result["price_metadata"] = {
                key: attrs[key]
                for key in (
                    "scope",
                    "price_scope",
                    "estimated",
                    "estimate",
                    "range",
                    "min",
                    "max",
                    "lower_bound",
                    "upper_bound",
                    "vat_included",
                    "basis",
                    "price_basis",
                    "price_min",
                    "price_max",
                    "estimate_range",
                    "price_type",
                )
                if key in attrs
            }
            unit = str(attrs.get("unit_of_measurement", "")).replace(" ", "").casefold()
            scale = 1.0
            if unit in ("c€/kwh", "ct/kwh", "cent/kwh", "cents/kwh"):
                scale = .01
            elif gas and unit in ("eur/m3", "€/m3", "eur/m³", "€/m³", "eur/nm3", "€/nm3", "eur/nm³", "€/nm³"):
                volume_unit = "Nm3" if "/n" in unit else "m3"
                conversion = GasConversion.from_config(config.get("gas_conversion"))
                factor = conversion.factor(volume_unit)
                scale = 1 / factor
                result.update(gas_kwh_per_volume=factor, gas_volume_unit=volume_unit,
                              gas_conversion_mode=conversion.mode,
                              gas_conversion_estimated=True)
            elif unit not in ("eur/kwh", "€/kwh"):
                raise ValueError("price_unit_must_be_EUR_per_kWh")
            price = float(state.state) * scale
            if not isfinite(price) or (gas and price <= 0):
                raise ValueError("invalid_price")
            policies = config.get("price_policies", {})
            policy = policies.get(price_entity) if isinstance(policies, dict) else None
            if policy is None:
                # Explicit integration-owned legacy contract, never inferred from attributes.
                policy = {
                    "mode": (
                        "fixed_declared"
                        if price_entity == DEFAULT_GAS_PRICE
                        else "interval_dynamic"
                    )
                }
                result["price_policy_legacy_fallback"] = True
            if not isinstance(policy, dict) or policy.get("mode") not in (
                "fixed_declared",
                "interval_dynamic",
            ):
                raise ValueError("price_policy_invalid")
            mode = policy["mode"]
            result["price_policy"] = mode

            def parse_date(value):
                stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError("price_validity_requires_timezone")
                return stamp

            valid_from = policy.get("valid_from") or attrs.get("valid_from")
            valid_until = policy.get("valid_until") or attrs.get("valid_until")
            if valid_from and now < parse_date(valid_from):
                raise ValueError("price_not_yet_valid")
            if valid_until and now >= parse_date(valid_until):
                raise ValueError(
                    "price_fixed_expired"
                    if mode == "fixed_declared"
                    else "price_interval_expired"
                )
            if mode == "fixed_declared":
                result["price_validity_status"] = (
                    "declared_window_unverified"
                    if valid_until
                    else "fixed_validity_unknown"
                )
                result["price_valid_until"] = valid_until
            else:
                stamp = getattr(state, "last_reported", None) or getattr(
                    state, "last_updated", None
                )
                if stamp is None:
                    raise ValueError("price_timestamp_missing")
                age = (now - stamp).total_seconds()
                limit = positive(policy.get("max_age_seconds", 7200))
                result["price_age_seconds"] = age
                result["price_validity_status"] = "dynamic_fresh"
                if not isfinite(age) or not 0 <= age <= limit:
                    raise ValueError("price_stale")
            scope = next(
                (
                    attrs[key]
                    for key in ("cost_scope", "price_scope", "scope")
                    if attrs.get(key) in ("variable_all_in", "energy_only")
                ),
                attrs.get("price_scope", attrs.get("scope")),
            )
            # Known local price contracts are estimates, not verified billing facts.
            known = price_entity in (DEFAULT_GAS_PRICE, DEFAULT_ELECTRICITY_PRICE)
            if scope is None and known:
                scope = "variable_all_in"
                result["scope_assumed_from_local_contract"] = True
            if scope not in ("variable_all_in", "energy_only"):
                raise ValueError("price_scope_unknown")
            if attrs.get("vat_included") is False:
                raise ValueError("price_excludes_VAT")
            if gas and attrs.get("basis", attrs.get("price_basis", "HHV")) not in (
                "HHV",
                "hhv",
            ):
                raise ValueError("gas_price_requires_HHV_basis")
            divisor = device["cop"] if source == "heat_pump" else device["efficiency"]
            result.update(
                status="estimate",
                reason="observe_only_not_dispatch",
                price=price,
                negative_electricity_price=(not gas and price < 0),
                price_scope=scope,
                heat_cost_eur_per_kwh=price / divisor,
                estimated=True,
                cop_verified=False if source == "heat_pump" else None,
                efficiency_basis=(
                    "delivered_heat_per_billed_HHV"
                    if gas
                    else "delivered_heat_per_electricity"
                ),
                warnings=[
                    "Tariff validity and delivered efficiency/COP not independently verified",
                    "Compare only equal cost scopes; fixed annual fees excluded",
                ],
            )
            if mode == "fixed_declared" and not valid_until:
                result["warnings"].append(
                    "Fixed tariff validity dates unknown; declared estimate, not verified current billing"
                )
            for low_key, high_key in (
                ("lower_bound", "upper_bound"),
                ("price_min", "price_max"),
                ("min", "max"),
            ):
                if low_key in attrs and high_key in attrs:
                    try:
                        low, high = float(attrs[low_key]) * scale, float(attrs[high_key]) * scale
                        if (
                            not all(isfinite(x) for x in (low, high))
                            or low > high
                            or (gas and low <= 0)
                        ):
                            raise ValueError("invalid range")
                        result["heat_cost_price_interval"] = [
                            low / divisor,
                            high / divisor,
                        ]
                    except (ValueError, TypeError, OverflowError):
                        result["warnings"].append("Invalid price uncertainty interval")
                    break
            if (
                source == "heat_pump"
                and device["cop_source"] == "midea_proxy_unverified"
            ):
                result["warnings"].append(
                    "Qlima uses copied Midea COP assumption, not verified"
                )
        except (ValueError, TypeError, OverflowError) as err:
            result["reason"] = str(err)
    return results

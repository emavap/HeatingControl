"""Regressions found by the standalone-HA acceptance run (real hass 2026.2.3 process)."""

import json
import pathlib

import pytest

from custom_components.heating_control.economics_flow import EconomicsFlowMixin

COMPONENT = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "heating_control"
BASE = {"mode": "physical", "gas_family": "H", "direct_factor": 11.4856, "pressure_kind": "gauge",
        "pressure_mbar": 21, "atmospheric_pressure_mbar": 1013.25, "temperature_c": 15,
        "compressibility_ratio": 1.0, "reference_pressure_mbar": 1013.25, "reference_temperature_c": 0}


class Flow(EconomicsFlowMixin):
    def __init__(self, settings=None):
        self._global_settings = dict(settings or {})

    async def async_step_device_economics(self):
        return {"step_id": "device_economics"}

    def async_show_form(self, **kwargs):
        return kwargs


def suggested(form):
    key = next(k for k in form["data_schema"].schema if k == "gross_calorific_value")
    return key.description["suggested_value"]


@pytest.mark.asyncio
async def test_resolved_family_default_gcv_is_not_frozen_into_other_family():
    flow = Flow()
    assert (await flow.async_step_gas_conversion(dict(BASE)))["step_id"] == "device_economics"
    assert "gross_calorific_value" not in flow._global_settings["gas_conversion"]
    assert suggested(await Flow(flow._global_settings).async_step_gas_conversion()) is None
    flow._global_settings["gas_conversion"]["gas_family"] = "L"
    from custom_components.heating_control.gas_conversion import GasConversion
    assert GasConversion.from_config(flow._global_settings["gas_conversion"]).gross_calorific_value == 10.0


@pytest.mark.asyncio
async def test_explicit_gcv_is_persisted_and_prefilled():
    flow = Flow()
    await flow.async_step_gas_conversion({**BASE, "gross_calorific_value": 11.2})
    assert flow._global_settings["gas_conversion"]["gross_calorific_value"] == 11.2
    assert suggested(await Flow(flow._global_settings).async_step_gas_conversion()) == 11.2


def test_translations_match_strings_for_custom_integration_ui():
    # Custom integrations are localized only from translations/<lang>.json; without it the HA
    # config/options UI shows raw field keys (observed in the real browser render).
    assert json.loads((COMPONENT / "translations" / "en.json").read_text()) == json.loads(
        (COMPONENT / "strings.json").read_text())

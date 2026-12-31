"""Shared, staged economics add/edit flow; no control side effects."""

import json
import voluptuous as vol
from .total_cost import validate as validate_total_cost
from .relative_ratio import validate as validate_relative_ratio
from .gas_conversion import GasConversion
from .follow_source import (DEVICES_KEY as FOLLOW_DEVICES, ENABLED_KEY as FOLLOW_ENABLED,
    FLOOR_DEFAULT, FLOOR_KEY as FOLLOW_FLOOR, FLOOR_MAX, FLOOR_MIN, FLOOR_STEP,
    eligible as eligible_followers, valid_floor)
from .source_profile import (ELECTRIC_KEY as SOURCE_ELECTRIC, ENABLED_KEY as SOURCE_ENABLED,
    GAS_KEY as SOURCE_GAS, with_old_names, profile as source_profile)
from .economic_dispatch import MODES, BANDS, validate_zones
from homeassistant.helpers import selector
from .device_economics import (
    DEFAULT_GAS_PRICE,
    DEFAULT_ELECTRICITY_PRICE,
    SOURCES,
    normalize_device,
    positive,
)


from .safety_policy import (OUTDOOR_MAX_AGE_DEFAULT_MIN, OUTDOOR_MAX_AGE_KEY,
    OUTDOOR_MAX_AGE_MAX_MIN, OUTDOOR_MAX_AGE_MIN_MIN, valid_outdoor_max_age_minutes)


class EconomicsFlowMixin:
    async def async_step_economic_prices(self, user_input=None):
        errors = {}
        model = None
        relative = None
        if user_input is not None:
            if 'schedule_total_cost_json' in user_input:
                try:
                    model = validate_total_cost(json.loads(user_input['schedule_total_cost_json']))
                    if model.get('mode') == 'active' and not user_input.get(
                            SOURCE_ENABLED, self._global_settings.get(SOURCE_ENABLED, False)):
                        raise ValueError('requires_commissioned_adapter')
                except (ValueError,TypeError):
                    errors['base'] = 'invalid_economics'
            if 'relative_heat_ratio_json' in user_input:
                try:
                    relative = validate_relative_ratio(json.loads(user_input['relative_heat_ratio_json']))
                    if relative.get('mode') == 'active' and not user_input.get(
                            SOURCE_ENABLED, self._global_settings.get(SOURCE_ENABLED, False)):
                        raise ValueError('requires_commissioned_adapter')
                except (ValueError,TypeError):
                    errors['base'] = 'invalid_economics'

            if OUTDOOR_MAX_AGE_KEY in user_input:
                value = user_input[OUTDOOR_MAX_AGE_KEY]
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                    user_input = {**user_input, OUTDOOR_MAX_AGE_KEY: value}
                if not valid_outdoor_max_age_minutes(value):
                    errors[OUTDOOR_MAX_AGE_KEY] = 'invalid_outdoor_max_age'
            if FOLLOW_FLOOR in user_input and not valid_floor(user_input[FOLLOW_FLOOR]):
                errors[FOLLOW_FLOOR] = 'invalid_follow_floor'
            if user_input.get(FOLLOW_ENABLED) is True:
                followers = user_input.get(FOLLOW_DEVICES, self._stored_followers())
                if not followers or not set(followers) <= set(
                        eligible_followers(self._selected_climate_entities, {**self._source_view(), **user_input})):
                    errors[FOLLOW_DEVICES] = 'invalid_follow_devices'
            if user_input.get(SOURCE_ENABLED) is True and (SOURCE_GAS in user_input or SOURCE_ELECTRIC in user_input):
                chosen = source_profile({**self._source_view(), **user_input})
                if (not chosen.gas or not chosen.electric
                        or not chosen.members <= set(self._selected_climate_entities)
                        or chosen.gas in user_input.get(SOURCE_ELECTRIC, ())):
                    errors[SOURCE_GAS] = 'invalid_source_devices'
            if user_input.get('source_selection_mode', 'legacy_temperature') not in MODES:
                errors['base'] = 'invalid_economics'
        if user_input is not None and not errors:
            self._global_settings.update(
                {k: v for k, v in user_input.items() if not k.startswith("policy_")
                 and k != "schedule_total_cost_json" and k != "relative_heat_ratio_json"}
            )
            if model is not None:
                self._global_settings['schedule_total_cost'] = model
            if relative is not None:
                self._global_settings['relative_heat_ratio'] = relative
            if self._global_settings.get(SOURCE_ENABLED) is True:
                # No false pair declaration is needed for this commissioned policy.
                self._global_settings['source_selection_mode'] = 'legacy_temperature'
                self._global_settings['source_selection_price_gate'] = False
            self._global_settings.update(with_old_names(self._global_settings))
            policies = dict(self._global_settings.get("price_policies", {}))
            for fuel in ("gas", "electricity"):
                entity = user_input[fuel + "_price_entity"]
                policies[entity] = {
                    "mode": user_input.get(
                        "policy_" + fuel,
                        (
                            "fixed_declared"
                            if entity == DEFAULT_GAS_PRICE
                            else "interval_dynamic"
                        ),
                    ),
                    "max_age_seconds": user_input.get(
                        "policy_" + fuel + "_max_age", 7200
                    ),
                }
                for bound in ("valid_from", "valid_until"):
                    value = user_input.get("policy_" + fuel + "_" + bound)
                    if value:
                        policies[entity][bound] = value
            self._global_settings["price_policies"] = policies
            return await self.async_step_gas_conversion()
        devices = source_profile(self._source_view())
        fields = {
            vol.Optional('schedule_total_cost_json', description={'suggested_value': json.dumps(
                self._global_settings.get('schedule_total_cost', {'mode':'off'}), indent=2)}):
                selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
            vol.Optional('relative_heat_ratio_json', description={'suggested_value': json.dumps(
                self._global_settings.get('relative_heat_ratio', {'mode':'off'}), indent=2)}):
                selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
            vol.Required(SOURCE_ENABLED,
                         default=self._global_settings.get(SOURCE_ENABLED, False)):
                selector.BooleanSelector(),
            vol.Optional(SOURCE_GAS, description={'suggested_value': devices.gas}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain='climate')),
            vol.Optional(SOURCE_ELECTRIC, description={'suggested_value': [
                    e for e in self._selected_climate_entities if e in devices.electric]}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain='climate', multiple=True)),
            vol.Required(OUTDOOR_MAX_AGE_KEY, default=self._global_settings.get(
                    OUTDOOR_MAX_AGE_KEY, OUTDOOR_MAX_AGE_DEFAULT_MIN)
                    if valid_outdoor_max_age_minutes(self._global_settings.get(
                        OUTDOOR_MAX_AGE_KEY, OUTDOOR_MAX_AGE_DEFAULT_MIN))
                    else OUTDOOR_MAX_AGE_DEFAULT_MIN):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=OUTDOOR_MAX_AGE_MIN_MIN, max=OUTDOOR_MAX_AGE_MAX_MIN, step=1,
                    mode='box', unit_of_measurement='min')),
            vol.Required(FOLLOW_ENABLED, default=self._global_settings.get(FOLLOW_ENABLED) is True):
                selector.BooleanSelector(),
            vol.Optional(FOLLOW_DEVICES, description={'suggested_value': self._stored_followers()}):
                selector.EntitySelector(selector.EntitySelectorConfig(domain='climate', multiple=True)),
            vol.Required(FOLLOW_FLOOR, default=self._global_settings.get(FOLLOW_FLOOR)
                         if valid_floor(self._global_settings.get(FOLLOW_FLOOR)) else FLOOR_DEFAULT):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=FLOOR_MIN, max=FLOOR_MAX, step=FLOOR_STEP, mode='box',
                    unit_of_measurement='°C')),
            vol.Required('source_selection_mode', default=self._global_settings.get('source_selection_mode', 'legacy_temperature')):
                selector.SelectSelector(selector.SelectSelectorConfig(options=list(MODES))),
            vol.Required(
                'source_selection_price_gate',
                default=self._global_settings.get('source_selection_price_gate', False),
            ): selector.BooleanSelector(),
        }
        for key, fallback in (
            ("gas_price_entity", DEFAULT_GAS_PRICE),
            ("electricity_price_entity", DEFAULT_ELECTRICITY_PRICE),
        ):
            fields[
                vol.Required(key, default=self._global_settings.get(key, fallback))
            ] = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        for fuel, fallback in (
            ("gas", DEFAULT_GAS_PRICE),
            ("electricity", DEFAULT_ELECTRICITY_PRICE),
        ):
            entity = self._global_settings.get(fuel + "_price_entity", fallback)
            policy = self._global_settings.get("price_policies", {}).get(entity, {})
            fields[
                vol.Required(
                    "policy_" + fuel,
                    default=policy.get(
                        "mode",
                        (
                            "fixed_declared"
                            if entity == DEFAULT_GAS_PRICE
                            else "interval_dynamic"
                        ),
                    ),
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["fixed_declared", "interval_dynamic"]
                )
            )
            fields[
                vol.Required(
                    "policy_" + fuel + "_max_age",
                    default=policy.get("max_age_seconds", 7200),
                )
            ] = selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=2678400, mode="box", unit_of_measurement="s"
                )
            )
            for bound in ("valid_from", "valid_until"):
                fields[
                    vol.Optional(
                        "policy_" + fuel + "_" + bound,
                        description={"suggested_value": policy.get(bound, "")},
                    )
                ] = selector.TextSelector()
        return self.async_show_form(
            step_id="economic_prices", data_schema=vol.Schema(fields), errors=errors
        )

    def _source_view(self):
        """The options as far as they are chosen in this flow."""
        return {**self._global_settings, 'climate_devices': list(self._selected_climate_entities)}

    def _stored_followers(self):
        """Configured followers that are still managed and allowed to follow."""
        stored = self._global_settings.get(FOLLOW_DEVICES)
        allowed = eligible_followers(self._selected_climate_entities, self._source_view())
        return [e for e in stored if e in allowed] if isinstance(stored, (list, tuple)) else []

    async def async_step_gas_conversion(self, user_input=None):
        """Typed gas m3->kWh conversion (calibrated historical factor or physical H/L gas)."""
        errors = {}
        stored = {**GasConversion().__dict__, **(self._global_settings.get('gas_conversion') or {})}
        if user_input is not None:
            conv = dict(user_input)
            if not conv.get('gross_calorific_value'):
                conv.pop('gross_calorific_value', None)  # family default (H 11.5 / L 10.0 kWh/Nm3)
            try:
                candidate = GasConversion.from_config(conv)
                candidate.factor('m3')
                if candidate.mode == 'physical':
                    candidate.factor('Nm3')
            except (ValueError, TypeError):
                errors['base'] = 'invalid_gas_conversion'
            else:
                saved = {k: getattr(candidate, k) for k in conv if hasattr(candidate, k)}
                family_default = 11.5 if candidate.gas_family == 'H' else 10.0
                if candidate.gross_calorific_value != family_default:
                    # Only an explicit user value is persisted: a resolved family default must keep
                    # following the family if it is edited later (never freeze H 11.5 into L gas).
                    saved['gross_calorific_value'] = candidate.gross_calorific_value
                else:
                    saved.pop('gross_calorific_value', None)
                self._global_settings['gas_conversion'] = saved
                self._economics_index = 0
                return await self.async_step_device_economics()
        d = user_input or stored

        def number(key, lo, hi, step=None, unit=None):
            cfg = dict(min=lo, max=hi, mode='box')
            if step:
                cfg['step'] = step
            if unit:
                cfg['unit_of_measurement'] = unit
            return vol.Required(key, default=d.get(key, stored[key])), selector.NumberSelector(selector.NumberSelectorConfig(**cfg))

        fields = dict([
            (vol.Required('mode', default=d.get('mode', stored['mode'])),
             selector.SelectSelector(selector.SelectSelectorConfig(options=['calibrated_invoice', 'physical']))),
            (vol.Required('gas_family', default=d.get('gas_family', stored['gas_family'])),
             selector.SelectSelector(selector.SelectSelectorConfig(options=['H', 'L']))),
            number('direct_factor', 5, 16, 0.001, 'kWh/m3'),
            (vol.Optional('gross_calorific_value', description={'suggested_value': (user_input or self._global_settings.get('gas_conversion') or {}).get('gross_calorific_value')}),
             selector.NumberSelector(selector.NumberSelectorConfig(min=5, max=16, step=0.001, mode='box', unit_of_measurement='kWh/Nm3'))),
            (vol.Required('pressure_kind', default=d.get('pressure_kind', stored['pressure_kind'])),
             selector.SelectSelector(selector.SelectSelectorConfig(options=['gauge', 'absolute']))),
            number('pressure_mbar', 0, 1600, 0.1, 'mbar'),
            number('atmospheric_pressure_mbar', 800, 1200, 0.1, 'mbar'),
            number('temperature_c', -30, 60, 0.1, 'C'),
            number('compressibility_ratio', 0.9, 1.1, 0.001),
            number('reference_pressure_mbar', 800, 1200, 0.01, 'mbar'),
            number('reference_temperature_c', -20, 30, 0.1, 'C'),
        ])
        return self.async_show_form(step_id='gas_conversion', data_schema=vol.Schema(fields), errors=errors)

    def _zone_candidates(self):
        economics = self._global_settings.get('device_economics', {})
        chosen = list(self._selected_climate_entities)
        return ([e for e in chosen if economics.get(e, {}).get('heat_source') == 'gas'],
                [e for e in chosen if economics.get(e, {}).get('heat_source') == 'heat_pump'])

    def _zone_config_view(self, zones):
        settings = self._global_settings
        return {
            'climate_devices': list(self._selected_climate_entities),
            'device_economics': settings.get('device_economics', {}),
            'schedules': list(getattr(self, '_pending_schedules', [])),
            'disabled_devices': settings.get('disabled_devices', []),
            'device_off_temperatures': getattr(self, '_device_off_temperatures', {}) or {},
            'economic_zones': zones,
        }

    def _needs_zone_step(self):
        consumed = self.__dict__.pop('_zones_done', False)
        return self._global_settings.get('source_selection_mode', 'legacy_temperature') != 'legacy_temperature' and not consumed

    async def _begin_economic_zones(self):
        self._zone_queue = list((self._global_settings.get('economic_zones') or {}).items())
        self._zones_new = {}
        self._zone_editing = None
        return await self._next_zone_step()

    async def _next_zone_step(self):
        gas, pumps = self._zone_candidates()
        schedules = [x for x in getattr(self, '_pending_schedules', []) if x.get('id')]
        if not gas or not pumps or not schedules:
            # Cannot define a valid zone now: keep stored zones untouched (never wipe silently);
            # runtime validation reports the reason and falls back to legacy control.
            self._zones_done = True
            return await self._economics_finish()
        if self._zone_queue:
            self._zone_editing = self._zone_queue.pop(0)
            return await self.async_step_economic_zone()
        return await self.async_step_economic_zone_add()

    async def async_step_economic_zone_add(self, user_input=None):
        errors = {}
        if user_input is not None and user_input.get('add_another'):
            self._zone_editing = None
            return await self.async_step_economic_zone()
        if user_input is not None:
            try:
                validate_zones(self._zone_config_view(self._zones_new))
            except (ValueError, TypeError, KeyError) as err:
                errors['base'] = 'invalid_zone'
                return self.async_show_form(
                    step_id='economic_zone_add',
                    data_schema=vol.Schema({vol.Required('add_another', default=not self._zones_new): selector.BooleanSelector()}),
                    errors=errors, description_placeholders={'zones': str(len(self._zones_new)), 'detail': str(err)})
            self._global_settings['economic_zones'] = self._zones_new
            self._zones_done = True
            return await self._economics_finish()
        return self.async_show_form(
            step_id='economic_zone_add',
            data_schema=vol.Schema({vol.Required('add_another', default=not self._zones_new): selector.BooleanSelector()}),
            description_placeholders={'zones': str(len(self._zones_new)), 'detail': ''})

    async def async_step_economic_zone(self, user_input=None):
        """One equivalent gas/heat-pump zone: members, comfort schedule, capacity COPs, policy."""
        gas, pumps = self._zone_candidates()
        used = {m for z in self._zones_new.values() for m in z['members']}
        key0, zone0 = self._zone_editing or ('', {})
        errors, detail = {}, ''
        if user_input is not None:
            if user_input.get('remove'):
                return await self._next_zone_step()
            name = str(user_input.get('name', '')).strip()
            try:
                if not name or name in self._zones_new:
                    raise ValueError('zone_name_required_and_unique')
                cops = {b: user_input['cop_' + b] for b in BANDS if user_input.get('cop_' + b)}
                zone = {
                    'members': [user_input['gas_member'], user_input['hp_member']],
                    'comfort_schedule_id': user_input['comfort_schedule_id'],
                    'exclusive_zone_control': bool(user_input.get('exclusive_zone_control')),
                    'comfort_ignores_outdoor_band': bool(user_input.get('comfort_ignores_outdoor_band')),
                    'heat_pump_capable_bands': list(cops), 'cop_by_band': cops,
                }
                for field in ('min_dwell_seconds', 'confirm_savings_seconds', 'relative_margin',
                              'absolute_margin', 'cop_uncertainty', 'manual_override_seconds', 'min_off_seconds'):
                    zone[field] = user_input[field]
                validate_zones(self._zone_config_view({**self._zones_new, name: zone}))
            except (ValueError, TypeError, KeyError) as err:
                errors['base'] = 'invalid_zone'
                detail = str(err)
            else:
                self._zones_new[name] = zone
                return await self._next_zone_step()
        d = user_input or {}
        members = zone0.get('members', [None, None])
        sched = [{'value': s.get('id'), 'label': s.get('name') or str(s.get('id'))}
                 for s in getattr(self, '_pending_schedules', []) if s.get('id')]

        def opt(items, current):
            allowed = [e for e in items if e not in used or e == current]
            return selector.SelectSelectorConfig(options=allowed or list(items))

        fields = {
            vol.Required('name', default=d.get('name', key0 or 'zone')): selector.TextSelector(),
            vol.Required('gas_member', default=d.get('gas_member', members[0] or (gas[0] if gas else None))):
                selector.SelectSelector(opt(gas, members[0])),
            vol.Required('hp_member', default=d.get('hp_member', members[1] or (pumps[0] if pumps else None))):
                selector.SelectSelector(opt(pumps, members[1])),
            vol.Required('comfort_schedule_id', default=d.get('comfort_schedule_id', zone0.get('comfort_schedule_id', sched[0]['value'] if sched else None))):
                selector.SelectSelector(selector.SelectSelectorConfig(options=sched or [''])),
            vol.Required('exclusive_zone_control', default=d.get('exclusive_zone_control', zone0.get('exclusive_zone_control', False))):
                selector.BooleanSelector(),
            vol.Required('comfort_ignores_outdoor_band', default=d.get('comfort_ignores_outdoor_band', zone0.get('comfort_ignores_outdoor_band', False))):
                selector.BooleanSelector(),
        }
        for band in BANDS:
            fields[vol.Optional('cop_' + band, description={'suggested_value': d.get('cop_' + band, zone0.get('cop_by_band', {}).get(band))})] = \
                selector.NumberSelector(selector.NumberSelectorConfig(min=0.1, max=20, step=0.01, mode='box'))
        for field, default, lo, hi, step in (
            ('min_dwell_seconds', 1800, 60, 86400, 1), ('confirm_savings_seconds', 300, 0, 7200, 1),
            ('relative_margin', 0.1, 0, 0.9, 0.01), ('absolute_margin', 0.005, 0, 1, 0.001),
            ('cop_uncertainty', 0.25, 0, 0.9, 0.01), ('manual_override_seconds', 7200, 60, 86400, 1),
        ('min_off_seconds', 300, 0, 3600, 1)):
            fields[vol.Required(field, default=d.get(field, zone0.get(field, default)))] = selector.NumberSelector(
                selector.NumberSelectorConfig(min=lo, max=hi, step=step, mode='box'))
        fields[vol.Optional('remove', default=False)] = selector.BooleanSelector()  # also: skip a new zone
        return self.async_show_form(step_id='economic_zone', data_schema=vol.Schema(fields), errors=errors,
                                    description_placeholders={'detail': detail})

    async def async_step_device_economics(self, user_input=None):
        index = getattr(self, "_economics_index", 0)
        if index >= len(self._selected_climate_entities):
            if hasattr(self, "_device_off_temperatures"):
                return await self.async_step_configure_device_off_temps()
            return await self.async_step_add_schedule()
        entity = self._selected_climate_entities[index]
        mapping = dict(self._global_settings.get("device_economics", {}))
        current = mapping.get(entity, {})
        errors = {}
        if user_input is not None:
            try:
                if user_input["heat_source"] == "unconfigured":
                    mapping.pop(entity, None)
                else:
                    raw = dict(user_input)
                    if raw["heat_source"] != "heat_pump":
                        raw["efficiency"] = positive(raw["efficiency_percent"]) / 100
                    mapping[entity] = normalize_device(raw)
                self._global_settings["device_economics"] = mapping
                self._economics_index = index + 1
                return await self.async_step_device_economics()
            except (ValueError, TypeError, KeyError, OverflowError):
                errors["base"] = "invalid_economics"
        defaults = user_input or current
        fields = {
            vol.Required(
                "heat_source", default=defaults.get("heat_source", "unconfigured")
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(options=["unconfigured", *SOURCES])
            ),
            vol.Optional(
                "cop", default=defaults.get("cop", 3.0)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0.01, max=20, step=0.01, mode="box")
            ),
            vol.Optional(
                "cop_source", default=defaults.get("cop_source", "user_estimate")
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["user_estimate", "manufacturer", "midea_proxy_unverified"]
                )
            ),
            vol.Required(
                "efficiency_percent",
                default=defaults.get(
                    "efficiency_percent", current.get("efficiency", 1.0) * 100
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.01, max=100, step=0.01, unit_of_measurement="%", mode="box"
                )
            ),
        }
        marker = (
            vol.Optional(
                "price_entity",
                description={"suggested_value": defaults["price_entity"]},
            )
            if defaults.get("price_entity")
            else vol.Optional("price_entity")
        )
        fields[marker] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        )
        return self.async_show_form(
            step_id="device_economics",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={"device": entity},
        )

"""Dynamic Lovelace dashboard strategy for Heating Control.

Four pages: Now, Schedules, Prices and Settings. Home Assistant stores the
generated layout once at every start, so everything that changes while running
comes from a live entity or template; nothing of the current state is written
into the layout as text.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence

_LOGGER = logging.getLogger(__name__)

try:
    from homeassistant.components.lovelace.strategy import Strategy as LovelaceStrategy
except ImportError:  # Home Assistant version without Lovelace strategies support
    LovelaceStrategy = None

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import slugify

from .follow_source import settings as follow_settings
from .const import (
    CONF_CLIMATE_DEVICES,
    CONF_DEVICE_TRACKERS,
    CONF_OUTDOOR_TEMP_SENSOR,
    DEVICE_SWITCH_ENTITY_TEMPLATE,
    DOMAIN,
    DEVICE_BINARY_ENTITY_TEMPLATE,
    SCHEDULE_BINARY_ENTITY_TEMPLATE,
    ENTITY_DECISION_DIAGNOSTICS,
    ENTITY_HEATING_OUTLOOK,
    ENTITY_OUTDOOR_TEMP_BAND,
    ENTITY_PRESENCE,
    MASTER_SWITCH_ENTITY_ID,
    SCHEDULE_SWITCH_ENTITY_TEMPLATE,
)

if TYPE_CHECKING:
    from homeassistant.components.lovelace.strategy import Strategy as StrategyType

SOURCE_WORDS = {"legacy": "each heater on its own schedule"}

if LovelaceStrategy is not None:
    Strategy: type[StrategyType] = LovelaceStrategy
    SUPPORTS_DASHBOARD_STRATEGY = True
else:
    SUPPORTS_DASHBOARD_STRATEGY = False

    class Strategy:  # type: ignore[misc]
        """Fallback base strategy for Home Assistant versions without native support."""

        def __init__(
            self, hass: HomeAssistant, config: Optional[dict[str, Any]] = None
        ) -> None:
            self.hass = hass
            self.config: dict[str, Any] = config or {}

        async def async_generate(self) -> Dict[str, Any]:
            """Raise as strategies are unsupported in this HA version."""
            raise NotImplementedError(
                "Lovelace dashboard strategies are not supported by this Home Assistant version"
            )


async def async_get_strategy(hass: HomeAssistant, config: dict[str, Any]) -> Strategy:
    """Return a Heating Control dashboard strategy instance."""
    if not SUPPORTS_DASHBOARD_STRATEGY:
        raise HomeAssistantError(
            "Lovelace dashboard strategies are not supported by this Home Assistant version"
        )
    return HeatingControlDashboardStrategy(hass, config)


class HeatingControlDashboardStrategy(Strategy):
    """Strategy that builds a Smart Heating dashboard from integration data."""

    def __init__(
        self, hass: HomeAssistant, config: Optional[dict[str, Any]] = None
    ) -> None:
        """Initialise the strategy."""
        super().__init__(hass, config or {})

    async def async_generate(self) -> Dict[str, Any]:
        """Return the Lovelace dashboard configuration.

        Four pages: Now, Schedules, Prices and Settings. The stored dashboard is
        only written when the integration is set up, so everything that changes
        while running is a live card or template; only configuration (names,
        times, temperatures) is written into the layout.
        """
        try:
            coordinator = self._resolve_coordinator()
            if coordinator is None:
                return self._build_message(
                    "Smart Heating",
                    "Heating Control integration is not loaded. "
                    "Add the integration and ensure it is configured before using this dashboard.",
                )

            entry_id = coordinator.config_entry.entry_id
            climates: Sequence[str] = self._get_config_list(coordinator, CONF_CLIMATE_DEVICES)
            trackers: Sequence[str] = self._get_config_list(coordinator, CONF_DEVICE_TRACKERS)
            snapshot = coordinator.data
            schedules = list((getattr(snapshot, "schedule_decisions", None) or {}).values())
            follow = follow_settings(coordinator.config)
            followers = list(follow.devices) if follow.enabled else []
            has_outdoor = bool(coordinator.config.get(CONF_OUTDOOR_TEMP_SENSOR))

            return {
                "title": "Smart Heating",
                "views": [
                    self._view("Now", "smart-heating", "mdi:thermostat", [
                        self._build_now(entry_id, climates, schedules, has_outdoor),
                        self._build_rooms(entry_id, climates, schedules, followers),
                    ]),
                    self._view("Schedules", "schedules", "mdi:calendar-clock",
                               self._build_schedules(entry_id, schedules)),
                    self._view("Prices", "cost-details", "mdi:chart-line",
                               self._build_prices(entry_id, followers)),
                    self._view("Settings", "controls", "mdi:tune-variant",
                               self._build_settings(entry_id, climates, trackers, has_outdoor)),
                ],
            }
        except Exception as err:
            _LOGGER.exception("Error generating dashboard: %s", err)
            return self._build_message(
                "Dashboard Error",
                f"An error occurred while generating the dashboard: {err}",
            )

    @staticmethod
    def _view(title, path, icon, sections) -> Dict[str, Any]:
        return {"title": title, "path": path, "icon": icon, "type": "sections",
                "max_columns": 2, "sections": [s for s in sections if s]}

    @staticmethod
    def _section(*cards) -> Dict[str, Any]:
        return {"type": "grid", "cards": [c for c in cards if c]}

    @staticmethod
    def _heading(text, icon, path=None) -> Dict[str, Any]:
        card = {"type": "heading", "heading": text, "icon": icon}
        if path:
            card["tap_action"] = {"action": "navigate", "navigation_path": path}
        return card

    @staticmethod
    def _markdown(content) -> Dict[str, Any]:
        return {"type": "markdown", "content": content}

    @staticmethod
    def _safe(text: str) -> str:
        """A configured name that cannot break a template or a table."""
        for char in "{}|<>\"'\\\n":
            text = text.replace(char, " " if char in "|\n" else "")
        return text.strip()

    @staticmethod
    def _tile(entity, name=None, icon=None, confirm=None, columns="full", **extra) -> Dict[str, Any]:
        card: Dict[str, Any] = {"type": "tile", "entity": entity,
                                "grid_options": {"columns": columns}}
        if name:
            card["name"] = name
        if icon:
            card["icon"] = icon
        if confirm:
            card["icon_tap_action"] = {"action": "toggle", "confirmation": {"text": confirm}}
        card.update(extra)
        return card

    def _climate_icon(self, entity_id: str, followers: Sequence[str] = ()) -> str:
        state = self.hass.states.get(entity_id) if getattr(self.hass, "states", None) else None
        modes = list((state.attributes.get("hvac_modes") if state else None) or [])
        if not modes:
            try:
                from homeassistant.helpers import entity_registry as er
                entry = er.async_get(self.hass).async_get(entity_id)
                modes = list((entry.capabilities or {}).get("hvac_modes") or [])
            except Exception:  # registry not available
                modes = []
        if entity_id in followers:
            return "mdi:water-boiler"
        if "cool" in modes:
            return "mdi:air-conditioner"
        if "auto" in modes:
            return "mdi:water-boiler"
        return "mdi:radiator"

    def _build_now(self, entry_id, climates, schedules, has_outdoor) -> Dict[str, Any]:
        names = ", ".join(f"'{e}': '{self._safe(self._friendly_name(e))}'" for e in climates)
        lines = [
            "{% set d = '" + ENTITY_DECISION_DIAGNOSTICS + "' %}",
            "{% set names = {" + names + "} %}",
            "{% if states(d) in ['unknown', 'unavailable'] %}",
            '<ha-alert alert-type="error">Smart Heating is not reporting. What you see may be old.</ha-alert>',
            "{% else %}",
            "{% if is_state('" + MASTER_SWITCH_ENTITY_ID + "', 'off') %}",
            '<ha-alert alert-type="warning">Automatic heating is OFF. No schedule is applied.</ha-alert>',
            "{% endif %}",
            "{% set bad = ((state_attr(d, 'control_issues') or []) | list) %}",
            "{% set late = ((state_attr(d, 'timed_out_devices') or []) | list) %}",
            "{% if bad or late %}",
            '<ha-alert alert-type="warning" title="A heater did not confirm">',
            "{% for x in bad %}{% set e = x.split(':')[0] %}{{ names.get(e, e) }}{{ x[e|length:] }}. {% endfor %}",
            "{% if not bad %}{% for e in late %}{{ names.get(e, e) }} {% endfor %}{% endif %}",
            "</ha-alert>",
            "{% endif %}",
            "{% set old = state_attr(d, 'input_issues') or [] %}",
            "{% if old %}",
            '<ha-alert alert-type="warning" title="Missing information">'
            "{{ old | join('. ') }}.</ha-alert>",
            "{% endif %}",
            "{% if state_attr(d, 'outdoor_missing_long') %}",
            '<ha-alert alert-type="error" title="No outdoor temperature for more than 4 hours">'
            "The heating still follows old weather. Check the outdoor sensor.</ha-alert>",
            "{% endif %}",
            "{% set n = state_attr(d, 'active_devices') %}",
            "{% if n is none %}## Plan unknown",
            "{% elif n == 0 %}## No heating planned now",
            "{% elif n == 1 %}## Planned now: 1 heater",
            "{% else %}## Planned now: {{ n }} heaters",
            "{% endif %}",
            "{% set s = state_attr(d, 'source_selection') or {} %}",
            "{% set c = s.values() | select('mapping') | selectattr('selected_source', 'defined') | list %}",
            "{% if c %}",
            "{% set sources = " + repr(SOURCE_WORDS) + " %}",
            "{% set src = c[0].get('selected_source') or 'unknown' %}",
            "**Source: {{ sources.get(src, src | replace('_', ' ')) }}** — "
            "{{ c[0].get('reason_text') or 'no reason given' }}",
            "{% endif %}",
            "",
        ]
        tail = ("{% if is_state('" + ENTITY_PRESENCE + "', 'on') %}Somebody is home"
                "{% elif is_state('" + ENTITY_PRESENCE + "', 'off') %}Nobody is home"
                "{% else %}Presence unknown{% endif %}")
        if has_outdoor:
            tail = ("{% set t = state_attr('" + ENTITY_OUTDOOR_TEMP_BAND + "', 'outdoor_temp') %}"
                    "Outside {{ (t | float | round(1) | string) ~ ' °C' if t is number else 'temperature unknown' }} · " + tail)
        lines += [tail, "{% endif %}"]
        return self._section(
            self._markdown("\n".join(lines)),
            self._tile(MASTER_SWITCH_ENTITY_ID, "Automatic heating", "mdi:thermostat-auto",
                       confirm="Switch automatic heating on or off for all heaters?"),
        )

    def _build_rooms(self, entry_id, climates, schedules, followers) -> Optional[Dict[str, Any]]:
        if not climates:
            return None
        names = {d.schedule_id: self._safe(d.name) for d in schedules}
        heaters, tiles = [], []
        for entity in climates:
            name = self._friendly_name(entity)
            tiles.append(self._tile(entity, name, self._climate_icon(entity, followers),
                                    state_content=["state", "current_temperature"]))
            heaters.append({
                "e": entity, "name": self._safe(name), "auto": self._device_switch_entity(entry_id, entity),
                "plan": DEVICE_BINARY_ENTITY_TEMPLATE.format(
                    entry=slugify(entry_id), device=slugify(entity.replace("climate.", "")))})
        # Only heaters with a plan, set by hand or in trouble; the tiles show the others.
        plan = "\n".join([
            "{% set sched = " + repr(names) + " %}",
            "{% set ns = namespace(rows=[]) %}",
            "{% for h in " + repr(heaters) + " %}",
            "{% set t = state_attr(h.plan, 'target_temp') %}",
            "{% set a = state_attr(h.plan, 'active_schedules') %}",
            "{% set m = state_attr(h.plan, 'hvac_mode') %}",
            "{% set set_to = state_attr(h.e, 'temperature') %}",
            "{% if states(h.e) in ['unknown', 'unavailable'] %}{% set x = '**offline**' %}",
            "{% elif is_state(h.auto, 'off') %}{% set x = 'by hand only' %}",
            "{% elif a is none %}{% set x = 'plan unknown' %}",
            "{% elif not a or m in [none, 'off'] %}{% set x = '' %}",
            "{% else %}{% set x = ('%g °C' | format(t) if t is number else m) ~ ' · ' ~ sched.get(a[0], 'schedule') %}",
            "{% if t is number and set_to is number and (set_to - t) | abs > 0.3 %}"
            "{% set x = x ~ '<br>now set to ' ~ '%g °C' | format(set_to) %}{% endif %}",
            "{% endif %}",
            "{% if x %}{% set ns.rows = ns.rows + ['| ' ~ h.name ~ ' | ' ~ x ~ ' |'] %}{% endif %}",
            "{% endfor %}",
            "{% if ns.rows %}",
            "| Heater | Plan now |",
            "|:--|:--|",
            "{{ ns.rows | join('\\n') }}",
            "{% else %}Nothing is planned for any heater now.{% endif %}",
        ])
        return self._section(
            self._heading("Rooms", "mdi:home-thermometer"),
            *tiles,
            self._markdown(plan),
        )

    def _build_schedules(self, entry_id, schedules) -> List[Dict[str, Any]]:
        if not schedules:
            return [self._section(self._markdown("No schedules configured."))]
        groups: Dict[tuple, list] = {}
        for decision in schedules:
            groups.setdefault(tuple(decision.devices), []).append(decision)
        sections = []
        for devices, items in groups.items():
            title = " + ".join(self._friendly_name(d) for d in devices) or "Other"
            rows = ["| Schedule | Time | Home / away | Now |", "|:--|:--|:--|:--|"]
            tiles = []
            for d in items:
                switch = self._schedule_switch_entity(entry_id, d.schedule_id)
                active = SCHEDULE_BINARY_ENTITY_TEMPLATE.format(
                    entry=slugify(entry_id), schedule=slugify(d.schedule_id))
                condition = getattr(d, "temp_condition", "always")
                weather = "" if condition == "always" else (
                    "<br><small>" + self._format_schedule_band(condition)[1].lower() + " weather</small>")
                time_str = "all day" if d.start_time == d.end_time else f"{d.start_time}–{d.end_time}"
                rows.append(
                    "| " + self._safe(d.name) + weather + " | " + time_str + " | "
                    + self._setting(d.hvac_mode_home, d.target_temp_home) + " / "
                    + self._setting(d.hvac_mode_away, d.target_temp_away) + " | "
                    "{% if is_state('" + switch + "', 'off') %}switched off"
                    "{% elif states('" + active + "') in ['unknown', 'unavailable'] %}unknown"
                    "{% elif is_state('" + active + "', 'on') %}**on now**"
                    "{% elif state_attr('" + active + "', 'in_time_window')"
                    " and not state_attr('" + active + "', 'presence_ok') %}waits for someone home"
                    "{% else %}–{% endif %} |")
                tiles.append(self._tile(
                    switch, d.name, "mdi:calendar-clock",
                    confirm=f"Switch the schedule {self._safe(d.name)} on or off?"))
            sections.append(self._section(
                self._heading(title, "mdi:calendar-clock"),
                self._markdown("\n".join(rows)),
                *tiles,
            ))
        return sections

    @staticmethod
    def _setting(mode, temp) -> str:
        if not mode:
            return "–"
        if mode == "off":
            return "off"
        if temp is None:
            return mode
        return f"{temp:g}°" if mode == "heat" else f"{mode} {temp:g}°"

    def _build_prices(self, entry_id, followers) -> List[Dict[str, Any]]:
        follower = self._build_follower_card(followers)
        outlook = ENTITY_HEATING_OUTLOOK
        status = (
            "{% set o = '" + outlook + "' %}"
            "{% set end = state_attr(o, 'horizon_end_local') %}"
            "{% if states(o) != 'ok' %}No price forecast: {{ (state_attr(o, 'reason') or states(o)) | replace('_', ' ') }}."
            "{% elif end %}Prices known until {{ as_datetime(end).strftime('%a %H:%M') }}. "
            "This page only informs; it switches nothing.{% endif %}"
        )
        return [
            self._section(
                self._heading("Cost of heat", "mdi:chart-line"),
                {"type": "custom:heating-control-outlook-card", "entity": outlook},
                self._markdown(status),
            ),
            self._section(
                self._heading("When electric may replace gas", "mdi:scale-balance"),
                {"type": "custom:heating-control-total-cost-card",
                 "entity": ENTITY_DECISION_DIAGNOSTICS, "entry_id": entry_id},
                follower,
            ),
        ]

    def _build_follower_card(self, followers) -> Optional[Dict[str, Any]]:
        """Live status of devices that follow the source decision (only if enabled)."""
        if not followers:
            return None
        lines = ["### Follows the same source choice"]
        for entity in followers:
            name = self._safe(self._friendly_name(entity))
            lines.append(
                "{% set f = ((state_attr('" + ENTITY_DECISION_DIAGNOSTICS
                + "', 'source_selection') or {}).get('followers') or {}).get('" + entity + "') or {} %}"
                "{% set a = f.get('applied_target') %}{% set p = f.get('scheduled_target') %}"
                "**" + name + "**: "
                "{% if not f %}no data{% elif f.get('following') %}set to {{ '%g °C' | format(a) if a is number else 'unknown' }}"
                " (schedule says {{ '%g °C' | format(p) if p is number else 'unknown' }})"
                "{% else %}on its own schedule{% endif %}")
        return self._markdown("\n\n".join(lines))

    def _build_settings(self, entry_id, climates, trackers, has_outdoor) -> List[Dict[str, Any]]:
        follow_tiles, hand_tiles = [], []
        for entity in climates:
            name = self._friendly_name(entity)
            follow_tiles.append(self._tile(
                self._device_switch_entity(entry_id, entity), name, self._climate_icon(entity),
                confirm=f"Change whether {self._safe(name)} follows the schedules?"))
            hand_tiles.append(self._tile(
                entity, name, self._climate_icon(entity),
                state_content=["state", "current_temperature"],
                features=[{"type": "target-temperature"}, {"type": "climate-hvac-modes", "style": "dropdown"}]))
        who = [self._tile(ENTITY_PRESENCE, "Somebody home", "mdi:home-account")]
        who += [self._tile(t, self._friendly_name(t)) for t in trackers]
        details = []
        if has_outdoor:
            details.append(self._tile(ENTITY_OUTDOOR_TEMP_BAND, "Outside", "mdi:thermometer",
                                      state_content=["state"]))
        details.append(self._tile(ENTITY_DECISION_DIAGNOSTICS, "Schedules in use", "mdi:chart-box-outline"))
        details.append({
            "type": "button", "name": "Check again now", "icon": "mdi:refresh", "icon_height": "32px",
            "tap_action": {"action": "perform-action", "perform_action": "homeassistant.update_entity",
                           "data": {"entity_id": ENTITY_DECISION_DIAGNOSTICS}},
        })
        return [
            self._section(self._heading("Follows the schedules", "mdi:calendar-check"), *follow_tiles)
            if follow_tiles else None,
            self._section(
                self._heading("Set by hand", "mdi:gesture-tap"),
                self._markdown("A change by hand lasts until the next change of schedule, presence or weather band, or a restart."),
                *hand_tiles) if hand_tiles else None,
            self._section(self._heading("Who is home", "mdi:home-account"), *who),
            self._section(self._heading("Details", "mdi:information-outline"), *details),
        ]

    @staticmethod
    def _format_schedule_band(temp_condition: str) -> tuple[str, str]:
        """Return a compact badge and readable label for a schedule band."""
        return {
            "always": ("ALL", "Always"),
            "not_cold": ("LEGACY", "Legacy above very cold"),
            "very_cold": ("VERY COLD", "Very cold"),
            "cold": ("COLD", "Cold"),
            "mild": ("MILD", "Mild"),
            "warm": ("WARM", "Warm"),
        }.get(
            temp_condition,
            (
                temp_condition.replace("_", " ").upper(),
                temp_condition.replace("_", " ").title(),
            ),
        )

    def _resolve_coordinator(self):
        """Return the coordinator for the requested config entry (or the first available)."""
        entry_id = self.config.get("entry_id")
        domain_data = self.hass.data.get(DOMAIN)
        if not domain_data:
            return None

        if entry_id:
            return domain_data.get(entry_id)

        # Fallback to the first coordinator for this integration
        return next(iter(domain_data.values()), None)

    def _friendly_name(self, entity_id: str) -> str:
        """Return a Home Assistant friendly name for an entity id.

        Checks multiple sources in order of preference:
        1. State attributes (friendly_name) - most accurate when available
        2. Entity registry (name or original_name) - available at boot before states
        3. Slugified entity_id - fallback when nothing else is available
        """
        if not entity_id:
            return ""

        # Try state attributes first (most accurate when available)
        hass_states = getattr(self.hass, "states", None)
        if hass_states:
            state = hass_states.get(entity_id)
            if state:
                friendly_name = state.attributes.get("friendly_name")
                if isinstance(friendly_name, str) and friendly_name.strip():
                    return friendly_name

                state_name = getattr(state, "name", None)
                if isinstance(state_name, str) and state_name.strip():
                    return state_name

        # Try entity registry (available earlier than states at boot)
        try:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(self.hass)
            entry = registry.async_get(entity_id)
            if entry:
                # Prefer user-set name, then original name
                if entry.name and entry.name.strip():
                    return entry.name
                if entry.original_name and entry.original_name.strip():
                    return entry.original_name
        except Exception:
            pass  # Entity registry not available or other error

        # Fallback to a slugified title when no friendly name is available
        return entity_id.split(".", 1)[-1].replace("_", " ").title()

    @staticmethod
    def _schedule_switch_entity(entry_id: str, schedule_id: str) -> str:
        """Return the switch entity id for toggling a schedule."""
        return SCHEDULE_SWITCH_ENTITY_TEMPLATE.format(
            entry=slugify(entry_id),
            schedule=slugify(schedule_id),
        )

    @staticmethod
    def _device_switch_entity(entry_id: str, device_entity_id: str) -> str:
        """Return the switch entity id for enabling/disabling a device."""
        # Extract device name from entity_id (e.g., climate.bedroom_ac -> bedroom_ac)
        device_slug = slugify(device_entity_id.replace("climate.", ""))
        return DEVICE_SWITCH_ENTITY_TEMPLATE.format(
            entry=slugify(entry_id),
            device=device_slug,
        )

    @staticmethod
    def _build_message(title: str, message: str) -> Dict[str, Any]:
        """Return a simple dashboard with a markdown message."""
        return {
            "title": title,
            "views": [
                {
                    "title": title,
                    "path": "smart-heating",
                    "type": "sections",
                    "sections": [
                        {
                            "type": "custom:heating-control-responsive-grid",
                            "cards": [
                                {
                                    "type": "markdown",
                                    "content": message,
                                }
                            ],
                        }
                    ],
                }
            ],
        }

    @staticmethod
    def _get_config_list(coordinator, key: str) -> Sequence[str]:
        """Return a list configuration value (options preferred over data)."""
        options = coordinator.config_entry.options
        if key in options:
            value = options.get(key)
            return value if value is not None else []
        data = coordinator.config_entry.data
        return data.get(key, [])

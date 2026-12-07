"""Typed device capabilities (pure). Facts are advertised/configured/verified, never guessed.

* off mode: ``true_off`` (hvac 'off' advertised, no frost setpoint configured),
  ``frost_setpoint`` (a configured low setpoint stands in for off: whole-house heat
  safety), ``unsupported`` (neither). ``off_evidence`` says why: advertised, configured
  or verified (only a user-declared verification upgrades it).
* fan support is independent: a device without fan modes still receives valid HVAC mode
  and temperature commands; the fan step is "not applicable", not a failure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from typing import Any

TRUE_OFF = "true_off"
FROST_SETPOINT = "frost_setpoint"
UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class DeviceCapabilities:
    entity_id: str
    off_mode: str = UNSUPPORTED
    off_evidence: str = "none"  # advertised | configured | verified | none
    frost_setpoint: float | None = None
    heat: bool = False
    fan: bool = False
    fan_modes: tuple[str, ...] = ()
    preset: bool = False
    temp_min: float | None = None
    temp_max: float | None = None
    temp_step: float | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    def can_turn_off_for_handover(self) -> bool:
        """Handover to another source requires an *observed true off*; frost setpoints do not qualify."""
        return self.off_mode == TRUE_OFF

    def fan_applicable(self) -> bool:
        return self.fan


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def derive_capabilities(
    entity_id: str,
    attributes: dict[str, Any] | None,
    *,
    off_temperature: float | None = None,
    verified_true_off: bool = False,
) -> DeviceCapabilities:
    attrs = attributes or {}
    modes = tuple(str(m) for m in (attrs.get("hvac_modes") or ()))
    notes: list[str] = []
    frost = _number(off_temperature)
    if frost is not None:
        off_mode, evidence = FROST_SETPOINT, "configured"
        if "off" in modes:
            notes.append("off advertised but a frost setpoint is configured: kept as frost setpoint")
    elif "off" in modes:
        off_mode, evidence = TRUE_OFF, "verified" if verified_true_off else "advertised"
    else:
        off_mode, evidence = UNSUPPORTED, "none"
    fan_modes = tuple(str(m) for m in (attrs.get("fan_modes") or ()))
    return DeviceCapabilities(
        entity_id=entity_id,
        off_mode=off_mode,
        off_evidence=evidence,
        frost_setpoint=frost,
        heat="heat" in modes,
        fan=bool(fan_modes),
        fan_modes=fan_modes,
        preset=bool(attrs.get("preset_modes")),
        temp_min=_number(attrs.get("min_temp")),
        temp_max=_number(attrs.get("max_temp")),
        temp_step=_number(attrs.get("target_temp_step") or attrs.get("target_temperature_step")),
        notes=tuple(notes),
    )

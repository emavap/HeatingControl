"""HHV volume conversion, not a tariff calculator. Pressures explicitly mbar."""
from dataclasses import dataclass
from math import isfinite

INVOICE_FACTOR = 5180 / 451

@dataclass(frozen=True)
class GasConversion:
    mode: str = 'calibrated_invoice'
    gas_family: str = 'H'
    direct_factor: float = INVOICE_FACTOR
    gross_calorific_value: float = 11.5  # assumed kWh/Nm3, not measured composition
    reference_pressure_mbar: float = 1013.25  # absolute
    reference_temperature_c: float = 0.0
    pressure_mbar: float = 21.0  # assumed Belgian domestic gauge; verify locally
    pressure_kind: str = 'gauge'
    atmospheric_pressure_mbar: float = 1013.25
    temperature_c: float = 15.0
    compressibility_ratio: float = 1.0  # Z_reference / Z_measured

    @classmethod
    def from_config(cls, config):
        raw = dict(config or {})
        family = raw.get('gas_family', 'H')
        raw.setdefault('gross_calorific_value', 11.5 if family == 'H' else 10.0)
        return cls(**raw)

    def factor(self, volume_unit='m3'):
        if self.mode not in ('calibrated_invoice', 'physical') or self.gas_family not in ('H', 'L'):
            raise ValueError('invalid gas mode/family')
        values = (self.direct_factor, self.gross_calorific_value, self.reference_pressure_mbar,
                  self.reference_temperature_c, self.pressure_mbar, self.atmospheric_pressure_mbar,
                  self.temperature_c, self.compressibility_ratio)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not isfinite(v) for v in values):
            raise ValueError('invalid gas numeric value')
        if not (5 <= self.direct_factor <= 16 and 5 <= self.gross_calorific_value <= 16
                and 800 <= self.reference_pressure_mbar <= 1200
                and -20 <= self.reference_temperature_c <= 30
                and 800 <= self.atmospheric_pressure_mbar <= 1200
                and -30 <= self.temperature_c <= 60
                and .9 <= self.compressibility_ratio <= 1.1):
            raise ValueError('gas reference outside physical bounds')
        if self.pressure_kind not in ('gauge', 'absolute'):
            raise ValueError('invalid pressure kind')
        absolute = self.pressure_mbar + (self.atmospheric_pressure_mbar if self.pressure_kind == 'gauge' else 0)
        if not 800 <= absolute <= 1600:
            raise ValueError('gas pressure outside domestic bounds')
        if volume_unit not in ('m3', 'Nm3'):
            raise ValueError('unsupported gas volume unit')
        if volume_unit == 'Nm3':
            # Nm3 is defined at reference_pressure_mbar / reference_temperature_c (default
            # 1013.25 mbar abs, 0 C) and the configured gross calorific value refers to those
            # same conditions: one correction only. The calibrated invoice factor describes
            # metered house m3 and has no defined relation to normalized volumes, so a
            # normalized price is rejected rather than silently mismatched.
            if self.mode != 'physical':
                raise ValueError('Nm3 requires physical gas conversion mode')
            return self.gross_calorific_value
        if self.mode == 'calibrated_invoice':
            return self.direct_factor
        return (self.gross_calorific_value * absolute / self.reference_pressure_mbar
                * (273.15 + self.reference_temperature_c) / (273.15 + self.temperature_c)
                * self.compressibility_ratio)

    def energy(self, volume, volume_unit='m3'):
        return volume * self.factor(volume_unit)

    def volume(self, energy, volume_unit='m3'):
        return energy / self.factor(volume_unit)

"""Offline CLI: JSON snapshot in, diagnostics out. Never contacts HA."""
import argparse
import importlib.util
import json
from pathlib import Path
import sys
spec = importlib.util.spec_from_file_location('thermal_cost', Path(__file__).parents[1] / 'custom_components/heating_control/thermal_cost.py')
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)

def observe(snapshot):
    options = dict(snapshot['options'])
    options['gas'] = m.Price(**snapshot['gas'])
    options['electricity'] = m.Price(**snapshot['electricity'])
    options['temperature'] = snapshot['temperature']
    options['temperature_age'] = snapshot['temperature_age']
    return m.evaluate(**options)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot')
    args = parser.parse_args()
    print(json.dumps(observe(json.loads(Path(args.snapshot).read_text())), indent=2, allow_nan=False))

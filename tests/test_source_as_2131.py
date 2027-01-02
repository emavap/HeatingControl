"""The gas/electric choice is that of 2.13.1: recorded there, repeated here to the second.

``blank``: no stored presence or band. ``known``: a normal restart, compared with a 2.13.1 that
knew the right presence and outdoor band at the first second. See bench/reference.py.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_every_recorded_start_is_repeated_exactly():
    recorded = json.loads((ROOT / 'tests/fixtures/source_2131.json').read_text())
    result = subprocess.run([sys.executable, '-m', 'bench.reference'], cwd=ROOT, capture_output=True, text=True,
                            env={**os.environ, 'PYTHONHASHSEED': '0'})
    assert result.returncode == 0, result.stderr
    now = json.loads(result.stdout)
    # Since 2.14.1 a phone that falls silent for a moment changes nothing: those starts are
    # the ones of 2.14.0 in which the phone kept answering.
    answering = json.loads((ROOT / 'tests/fixtures/silent_phone_2140.json').read_text())
    assert len(answering) >= 6
    recorded['blank'].update(answering)
    for mode in ('blank', 'known'):
        assert len(recorded[mode]) == 80 and now[mode].keys() == recorded[mode].keys()
        assert not {s for s in recorded[mode] if now[mode][s] != recorded[mode][s]}, mode

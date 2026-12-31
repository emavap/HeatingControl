"""Every reason that the source decision can give has plain words."""
import re
from pathlib import Path

from custom_components.heating_control import reasons


def test_every_reason_in_the_code_has_words():
    root = Path(reasons.__file__).parent
    found = set()
    for name in ('source_profile.py', 'relative_ratio.py', 'total_cost.py', 'coordinator.py'):
        text = (root / name).read_text()
        found |= set(re.findall(r"safe_gas\('([a-z_]+)'\)", text))
        found |= set(re.findall(r"return '(?:gas|legacy)', '([a-z_]+)'", text))
        found |= set(re.findall(r"""reason['"]?\]?\s*[=:]\s*['"]((?:relative|total|no_e|electric|gas_|confirmed)[a-z_]+)['"]""", text))
        found |= set(re.findall(r"desired, reason = 'gas', '([a-z_]+)'", text))
    found.discard('gas_backed_profile_no_pair_dispatch')  # tells why zone pairs are off, not a decision
    assert len(found) > 18
    assert not found - set(reasons.WORDS), found - set(reasons.WORDS)
    assert not any('_' in words for words in reasons.WORDS.values())


def test_waiting_and_unknown_reasons_stay_readable():
    text = reasons.describe('hold_dwell:relative_electric_clearly_cheaper')
    assert text == f'{reasons.HOLD}; now electric heating is cheap enough'
    assert reasons.describe('something_new') == 'something new'
    assert reasons.describe(None) == reasons.describe('') == 'no reason given'

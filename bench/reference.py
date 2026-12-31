"""Checksums of random starts, to compare releases: source with reason at every cycle, and every command.

    PYTHONHASHSEED=0 python3 -m bench.reference      (prints JSON; the order of a set must be fixed)

``tests/fixtures/source_2131.json`` was made with this file on 2.13.1 (neutral device names).
There ``known`` means: the right presence and outdoor band were known at the first second.
"""
import hashlib
import json
import logging

from bench import scenario
from bench.random_starts import play
from bench.random_starts import scenario as events_of

STARTS = 80


def digest(run):
    # Two command lanes may send at the same moment; their order says nothing.
    text = json.dumps([[list(s[:3]) for s in run['sources']], sorted(json.dumps(list(c)) for c in run['commands'])])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def main(known='known'):
    logging.disable(logging.CRITICAL)
    options = scenario.config()

    def late(seed):
        return any(at == 0 and entity in options['device_trackers'] and value is None
                   for at, entity, value in events_of(seed, options)['events'])
    blank = [s for s in range(1000) if not late(s)][:STARTS]
    memory = [s for s in range(1000) if events_of(s, options)['kind'] != 'phones'][:STARTS]
    return {'blank': {str(s): digest(play(s, options, 'blank')) for s in blank},
            'known': {str(s): digest(play(s, options, known)) for s in memory}}


if __name__ == '__main__':
    import sys
    print(json.dumps(main(*sys.argv[1:]), indent=1))

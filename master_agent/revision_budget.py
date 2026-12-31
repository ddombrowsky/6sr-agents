"""How many cloud revisions this container may still make this month.

Counted in units of one gpt-oss:120b revision, about $0.01 (measured 2026-12-30: gpt $0.01,
glm-5.3-flash $0.10; 2026-12-31, on the null domain: beam $0.017). Local models are free and never counted. master-agent.py asks before a
revision and charges it once the model has answered, so an unreachable model costs nothing.

One count per container, and only for revisions: the emperor's own model is not in it. It is
a budget, not a security boundary -- the file is writable by the loop's user.
"""
import json
import os
import time
from pathlib import Path

USAGE_FILE = Path('/opt/run/revision_usage.json')      # {"2026-12": units}
DEFAULT_CAP = 300
UNITS = {'gpt-oss:120b-cloud': 1, 'glm-5.3-flash:cloud': 10, 'beam:cloud': 2}
UNKNOWN_UNITS = 30      # a cloud model nobody has priced: a deliberately high guess


def cap():
    """REVISION_CAP_PER_MONTH, or None for no cap ('off')."""
    raw = os.environ.get('REVISION_CAP_PER_MONTH', '').strip().lower()
    if raw == 'off':
        return None
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_CAP


def units(model):
    tag = model.rsplit(':', 1)[-1]
    if tag != 'cloud' and not tag.endswith('-cloud'):
        return 0
    return UNITS.get(model, UNKNOWN_UNITS)


def _usage():
    try:
        return json.loads(USAGE_FILE.read_text())
    except FileNotFoundError:
        return {}


def check(model):
    """(ok, one line saying why or how much is left). An unreadable count is a no."""
    need, limit = units(model), cap()
    if not need:
        return True, f'{model} is local and not counted'
    if limit is None:
        return True, 'no monthly cap (REVISION_CAP_PER_MONTH=off)'
    try:
        used = int(_usage().get(time.strftime('%Y-%m'), 0))
    except Exception as e:
        return False, f'cannot read {USAGE_FILE} ({e}); fix or delete it'
    line = f'{used} of {limit} units used this month, {model} costs {need}'
    if used + need > limit:
        return False, (f'monthly revision cap reached: {line}. Raise REVISION_CAP_PER_MONTH '
                       f'in /opt/env.sh, or use a local model')
    return True, line


def charge(model):
    """Record one revision by `model`."""
    need = units(model)
    if not need:
        return
    month = time.strftime('%Y-%m')
    usage = _usage()
    usage[month] = int(usage.get(month, 0)) + need
    tmp = USAGE_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(usage))
    os.replace(tmp, USAGE_FILE)

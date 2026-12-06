"""Where tools keep their caches.

Beside the code, as always, when that is writable. The evolutionary loop runs as an
unprivileged user that cannot write /opt/tools (master_agent/loop_user.py), so there it is
/opt/run/cache, seeded once from whatever caches already sit beside the code.
"""
import os
import shutil
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _pick():
    if os.access(_HERE, os.W_OK):
        return _HERE
    d = Path('/opt/run/cache')
    try:
        if not d.exists():
            d.mkdir(parents=True)
            for f in _HERE.glob('.*.json'):
                shutil.copyfile(f, d / f.name)
    except OSError:
        pass        # every caller treats an unwritable cache as a cache miss
    return d


DIR = _pick()

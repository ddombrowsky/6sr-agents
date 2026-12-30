#!/usr/bin/env python3
"""The web UI's reader: answers questions about strategies as the unprivileged loop user.

web_ui.py runs as root and never opens a file the loop can write: a planted symlink would
have it read the coin's secret, and a planted git config would have it run code. So it
starts this, which drops to loop_user.USER first and then answers one JSON request per line
on stdin with one JSON line on stdout. Its answers are only ever displayed.
"""
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import loop_user

STATE_FILE = Path('/opt/strategy_state.json')
LIVE_FILE = Path('/opt/live_strategy.json')
TRADES = Path('/opt/trades')
RUN_LOGS = Path('/opt/emperor_logs')
RUN_DIR = Path('/opt/run')
MAX_BYTES = 400_000
OBS_TTL_S = 60      # for some domains an observation is a rate-limited network call
_obs = {}


def _state():
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}


def _dir(name):
    state = _state()
    if name not in state:
        raise ValueError(f'unknown strategy {name!r}')
    return Path(state[name]['path'])


def _read(path, tail=False):
    """A regular file's text, at most MAX_BYTES of it. Symlinks are refused."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {'text': '', 'missing': True, 'cut': False}
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('not a regular file')
        cut = st.st_size > MAX_BYTES
        if cut and tail:
            f.seek(-MAX_BYTES, os.SEEK_END)
            f.readline()
        return {'text': f.read(MAX_BYTES).decode('utf-8', 'replace'), 'cut': cut,
                'size': st.st_size, 'mtime': st.st_mtime}


def _git(d, *args):
    r = subprocess.run(['git', '-c', f'safe.directory={d}', '-C', str(d), '--no-pager', *args],
                       capture_output=True, timeout=30)
    if r.returncode != 0:
        raise ValueError(r.stderr.decode('utf-8', 'replace').strip() or f'git {args[0]} failed')
    return r.stdout[:MAX_BYTES].decode('utf-8', 'replace')


def table():
    import leaderboard
    domain = leaderboard.DOMAIN
    state = leaderboard.load_state()
    if time.time() - _obs.get('at', 0) > OBS_TTL_S:
        obs = domain.observe()
        _obs.update(at=time.time(), obs=obs)
    obs = _obs['obs']
    note = domain.OBSERVE_FAILURE_NOTE if obs is None else domain.observation_line(obs).strip()
    if obs is not None and state:
        obs = domain.observe_population(obs, state)
    rows, idle = leaderboard.collect(state, obs)
    out, headers = [], []
    for name, status, pid, score, count, age_s, max_score, _extra in rows:
        cells = leaderboard.table_cells(name, state[name])
        headers += [h for h in cells if h not in headers]
        out.append(dict(name=name, status=status, pid=pid, score=score, actions=count,
                        age_s=age_s, max_score=max_score, idle=name in idle, cells=cells,
                        revised_at=state[name].get('revised_at')))
    try:
        jobs = bool(domain.background_jobs_alive())
    except Exception:
        jobs = None
    blind = leaderboard.replay_blind(state)
    return dict(rows=out, headers=headers, note=note, domain=domain.NAME, jobs_alive=jobs,
                blind=blind, keep_top_n=leaderboard.monitor.KEEP_TOP_N, at=time.time())


def prompt(name, model):
    import monitor
    os.environ['MASTER_AGENT_MODEL'] = model
    with tempfile.TemporaryDirectory(prefix='ui_prompt_') as tmp:
        path = Path(tmp) / 'prompt.md'
        ready, error = monitor.prepare_in_place(name, path)
        if error:
            raise ValueError(error)
        return dict(text=path.read_text(), notes=ready['notes'])


def live():
    try:
        return (json.loads(LIVE_FILE.read_text()) or {}).get('name')
    except Exception:
        return None


def names():
    return dict(names=sorted(_state()), live=live())


def budget(model_name):
    import revision_budget
    ok, line = revision_budget.check(model_name)
    return dict(ok=ok, line=line)


def files(name):
    d = _dir(name)
    tracked = _git(d, 'ls-files', '-z', '--cached', '--others', '--exclude-standard').split('\0')
    found = [f for f in dict.fromkeys(tracked) if f and (d / f).is_file() and not (d / f).is_symlink()]
    if (d / 'state.json').is_file():
        found.append('state.json')
    first = {'main.py': 0, 'model.py': 1, 'config.json': 2}
    return sorted(set(found), key=lambda f: (first.get(f, 9), f))[:500]


def file(name, path):
    if path not in files(name):
        raise ValueError('no such file in this strategy')
    d = _dir(name)
    if (d / path).resolve() != d.resolve() / path:
        raise ValueError('path goes through a symlink')
    return _read(d / path)


def log(name, which):
    _dir(name)
    return _read(TRADES / {'activity': f'{name}.log', 'output': f'{name}.run.log'}[which], tail=True)


def _listing(d, pattern):
    out = []
    for p in d.glob(pattern):
        st = p.lstat()
        if stat.S_ISREG(st.st_mode):
            out.append(dict(file=p.name, size=st.st_size, mtime=st.st_mtime))
    return sorted(out, key=lambda x: -x['mtime'])[:200]


def runs():
    return _listing(RUN_LOGS, '*.log')


def transcripts(name):
    _dir(name)
    return _listing(RUN_DIR, f'rev_{name}_*.log')


def runlog(filename):
    if not re.fullmatch(r'[\w.-]+\.log', filename):
        raise ValueError('bad log name')
    return _read((RUN_DIR if filename.startswith('rev_') else RUN_LOGS) / filename, tail=True)


def history(name):
    text = _git(_dir(name), 'log', '-n', '100', '--format=%H%x1f%at%x1f%s')
    return [dict(zip(('rev', 'at', 'subject'), line.split('\x1f', 2)))
            for line in text.splitlines()]


def diff(name, rev):
    if not re.fullmatch(r'[0-9a-f]{40}', rev):
        raise ValueError('bad revision')
    return _git(_dir(name), 'show', '--no-ext-diff', '--no-textconv', '--stat', '-p', rev)


OPS = {f.__name__: f for f in (table, prompt, names, budget, files, file, log, runs, transcripts,
                               runlog, history, diff)}


def main():
    loop_user.drop()
    # Everything else that prints, here or in a child, must not reach the reply stream.
    out = os.fdopen(os.dup(1), 'w')
    os.dup2(2, 1)
    requests = os.fdopen(os.dup(0), 'r')
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    for line in requests:
        req = json.loads(line)
        try:
            reply = {'ok': True, 'value': OPS[req['op']](**req['args'])}
        except (Exception, SystemExit) as e:
            reply = {'ok': False, 'error': f'{e}' or type(e).__name__}
        out.write(json.dumps(reply) + '\n')
        out.flush()


if __name__ == '__main__':
    main()

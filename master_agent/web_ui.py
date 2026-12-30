#!/usr/bin/env python3
"""Web UI for operating this container. Start it with /opt/ui.sh; `ui.sh url` prints the link.

Shows the leaderboard, starts and stops strategies, revises one in place, runs one monitor
cycle, sets the revision model, and shows code, logs and history.

It does nothing itself. Strategies go through strat_manager.py and revisions and cycles
through once.sh, so the locks, gates and refusals are the same as from a shell.

WHO MAY USE IT. It runs as root, because once.sh must. The strategies are code a model wrote
and share this container's network, so every request needs a token that only root can read
(TOKEN_FILE); a page in the operator's browser cannot post either, since POSTs also need a
header no foreign page can send. Anything the loop can write is read by web_ui_worker.py as
the loop's own user, and shown as text.
"""
import ast
import hmac
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HERE = Path(__file__).resolve().parent
OPT = Path('/opt')
PORT = int(os.environ.get('UI_PORT', '8600'))
TOKEN_FILE = Path(os.environ.get('UI_TOKEN_FILE', '/root/.ssr_ui_token'))
ENV_FILE = OPT / 'env.sh'
LOCK_FILE = OPT / 'run/.monitor.lock'
LOG_DIR = OPT / 'emperor_logs'
LOOP_UID = 1100
NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}')
MODEL_LINE = re.compile(r'^\s*export\s+MASTER_AGENT_MODEL=(.*)$', re.M)
MAX_BODY = 2_000_000
COOKIE = 'ssr_ui_' + re.sub(r'\W', '', socket.gethostname())   # cookies ignore the port


class Refused(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def load_token():
    try:
        return TOKEN_FILE.read_text().strip()
    except FileNotFoundError:
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        token = secrets.token_urlsafe(24)
        with os.fdopen(fd, 'w') as f:
            f.write(token)
        return token


class Worker:
    """One web_ui_worker.py process, restarted when it dies, hangs or its code changes."""

    def __init__(self, timeout):
        self.timeout, self.lock, self.proc, self.code = timeout, threading.Lock(), None, None

    def _stop(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc = None

    def ask(self, op, **args):
        with self.lock:
            code = max(p.stat().st_mtime for p in HERE.glob('*.py'))
            if self.proc and (self.proc.poll() is not None or code != self.code):
                self._stop()
            if not self.proc:
                self.code = code
                self.proc = subprocess.Popen(
                    [sys.executable, '-B', str(HERE / 'web_ui_worker.py')], cwd=str(OPT),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            timer = threading.Timer(self.timeout, self.proc.kill)
            timer.start()
            try:
                self.proc.stdin.write(json.dumps({'op': op, 'args': args}) + '\n')
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
            except OSError:
                line = ''
            finally:
                timer.cancel()
            if not line:
                self._stop()
                raise Refused(f'the reader gave no answer to "{op}"; see the UI log', 502)
        reply = json.loads(line)
        if not reply['ok']:
            raise Refused(reply['error'])
        return reply['value']


# Two, so that a slow table (network, big logs) never blocks reading a file.
slow, fast = Worker(180), Worker(45)


# ------------------------------------------------------------------------- the model

def models():
    """{nickname: model}, read from master-agent.py's source rather than by importing it."""
    for node in ast.parse((HERE / 'master-agent.py').read_text()).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') == 'MODEL_NICKNAMES':
            return ast.literal_eval(node.value)
    return {}


def current_model():
    """What once.sh would use: env.sh's, else its own default."""
    found = MODEL_LINE.findall(ENV_FILE.read_text())
    return found[-1].strip().strip('\'"') if found else 'qwen'


def set_model(nick):
    if nick not in models() or not re.fullmatch(r'[a-z0-9_-]+', nick):   # root sources this file
        raise Refused(f'unknown model {nick!r}')
    text = ENV_FILE.read_text()
    line = f'export MASTER_AGENT_MODEL={nick}'
    if MODEL_LINE.search(text):
        text = MODEL_LINE.sub(line, text)
    else:
        text = text.rstrip('\n') + f'\n\n# Set from the web UI.\n{line}\n'
    st = ENV_FILE.stat()
    tmp = ENV_FILE.with_name('.env.sh.ui')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(text)
        os.fchown(f.fileno(), st.st_uid, st.st_gid)
        os.fchmod(f.fileno(), st.st_mode & 0o777)
    os.replace(tmp, ENV_FILE)


# --------------------------------------------------------------------- runs (once.sh)

job = {}                        # the last run started from here
job_lock = threading.Lock()


def _proc(pid):
    """(uid, argv, parent) of a process, or None."""
    try:
        argv = Path(f'/proc/{pid}/cmdline').read_bytes().decode('utf-8', 'replace').split('\0')
        status = Path(f'/proc/{pid}/status').read_text()
        field = lambda k: int(re.search(rf'^{k}:\s+(\d+)', status, re.M).group(1))
        return field('Uid'), argv, field('PPid')
    except (OSError, AttributeError):
        return None


def running_monitor():
    """The monitor.py holding the lock, whoever started it, or None. The lock file is the
    loop's to write, so a pid out of it counts only if it really is the loop's monitor."""
    try:
        fd = os.open(LOCK_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as f:
            pid = int(f.read(20).strip())
    except (OSError, ValueError):
        return None
    info = _proc(pid)
    if not info or info[0] != LOOP_UID or not any(a.endswith('monitor.py') for a in info[1]):
        return None
    argv = info[1]
    strategy = argv[argv.index('--revise') + 1] if '--revise' in argv[:-1] else None
    return dict(pid=pid, kind='revise' if strategy else 'cycle', strategy=strategy)


def job_status():
    mon = running_monitor()
    with job_lock:
        mine = {k: job.get(k) for k in ('kind', 'strategy', 'log', 'started', 'ended', 'rc', 'model')}
        alive = bool(job) and job['ended'] is None
    if alive:
        return dict(mine, running=True, here=True)
    if mon:
        return dict(mon, running=True, here=False)
    return dict(mine, running=False, here=bool(job))


def start_job(kind, strategy=None, prompt=None):
    model = current_model()
    if model not in models():
        raise Refused(f'env.sh names an unknown model, {model!r}; pick one first')
    with job_lock:
        if (job and job['ended'] is None) or running_monitor():
            raise Refused('a cycle or revision is already running', 409)
        log = f'monitor-ui-{time.strftime("%Y%m%d_%H%M%S")}.log'
        cmd = [str(OPT / 'once.sh')]
        if strategy:
            cmd += ['--strategy', strategy, '--yes', '--prompt-stdin']
        # Its own session and no pipe back to here: restarting the UI must not take a
        # half-done revision with it. The log is how its progress is read.
        proc = subprocess.Popen(
            cmd, cwd=str(OPT), start_new_session=True,
            env=dict(os.environ, MASTER_AGENT_MODEL=model, ONCE_LOG=str(LOG_DIR / log)),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        job.clear()
        job.update(kind=kind, strategy=strategy, log=log, model=model, started=time.time(),
                   ended=None, rc=None)
        this = dict(job)

    def follow():
        try:
            proc.stdin.write((prompt or '').encode())
            proc.stdin.close()
        except OSError:
            pass                # once.sh refused before reading it
        rc = proc.wait()
        with job_lock:
            if job.get('log') == this['log']:
                job.update(rc=rc, ended=time.time())
    threading.Thread(target=follow, daemon=True).start()
    return this


def stop_job():
    """TERM the running monitor. A revision restores and restarts its strategy; a cycle just
    ends, so what it was waiting on is stopped too, or the model would go on spending."""
    mon = running_monitor()
    if not mon:
        raise Refused('nothing is running', 409)
    pids = [mon['pid']]
    if mon['kind'] == 'cycle':
        parents = {int(p.name): _proc(p.name) for p in Path('/proc').iterdir() if p.name.isdigit()}
        for pid in pids:        # grows while it is walked: children, then theirs
            pids += [p for p, info in parents.items()
                     if info and info[2] == pid and info[0] == LOOP_UID]
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    return mon


# ------------------------------------------------------------------------ strategies

def known(name):
    """`name` if it is a registered strategy, and the live one's name."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise Refused('bad strategy name')
    reg = fast.ask('names')
    if name not in reg['names']:
        raise Refused(f'unknown strategy {name!r}', 404)
    return name, reg['live']


def manage(action, name, live_ok=False):
    name, live = known(name)
    mon = running_monitor()
    if mon and mon['strategy'] == name:
        raise Refused(f'{name} is being revised', 409)
    if action == 'stop' and live == name and live_ok is not True:
        raise Refused(f'{name} is the LIVE strategy and may hold a real position', 409)
    r = subprocess.run([str(OPT / 'strat_manager.py'), action, name], cwd=str(OPT),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    text = (r.stdout + r.stderr).strip()
    if r.returncode != 0:
        raise Refused(text or f'{action} failed', 500)
    return dict(message=text)


def status():
    nick, all_models = current_model(), models()
    marker = lambda f: (OPT / f).exists()
    return dict(
        host=socket.gethostname(), domain=os.environ.get('DOMAIN', 'sdex'), job=job_status(),
        model=nick, models=all_models, live=fast.ask('names')['live'],
        budget=fast.ask('budget', model_name=all_models.get(nick, nick)),
        emperor='parked' if marker('emperor.sh.UNMANAGED') else 'active')


GETS = {
    'status': lambda q: status(),
    'table': lambda q: slow.ask('table'),
    'prompt': lambda q: slow.ask('prompt', name=known(q['name'])[0], model=current_model()),
    'files': lambda q: fast.ask('files', name=q['name']),
    'file': lambda q: fast.ask('file', name=q['name'], path=q['path']),
    'log': lambda q: fast.ask('log', name=q['name'], which=q['which']),
    'transcripts': lambda q: fast.ask('transcripts', name=known(q['name'])[0]),
    'history': lambda q: fast.ask('history', name=q['name']),
    'diff': lambda q: fast.ask('diff', name=q['name'], rev=q['rev']),
    'runs': lambda q: fast.ask('runs'),
    'runlog': lambda q: fast.ask('runlog', filename=q['file']),
}


def post_revise(b):
    name, live = known(b['name'])
    if live == name:
        raise Refused(f'{name} is the live strategy; it cannot be revised in place', 409)
    if not isinstance(b['prompt'], str) or not b['prompt'].strip():
        raise Refused('the prompt is empty')
    return start_job('revise', name, b['prompt'])


POSTS = {
    'start': lambda b: manage('start', b['name']),
    'stop': lambda b: manage('stop', b['name'], b.get('live_ok')),
    'model': lambda b: set_model(b['model']),
    'cycle': lambda b: start_job('cycle'),
    'revise': post_revise,
    'stopjob': lambda b: stop_job(),
}


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = 'ssr-ui', ''
    protocol_version = 'HTTP/1.1'
    timeout = 60
    token = None

    def log_message(self, *a):      # would write the token of the first request to the log
        pass

    def send(self, status, body, kind='application/json', **headers):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        for k, v in {'Content-Type': f'{kind}; charset=utf-8', 'Content-Length': str(len(data)),
                     'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                     'Referrer-Policy': 'no-referrer',
                     'Content-Security-Policy': "default-src 'none'; script-src 'unsafe-inline'; "
                     "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                     "base-uri 'none'; form-action 'none'", **headers}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        try:
            got = SimpleCookie(self.headers.get('Cookie', ''))[COOKIE].value
        except Exception:
            return False
        return hmac.compare_digest(got.encode(), self.token.encode())

    def answer(self, table, key, args):
        try:
            if key not in table:
                raise Refused('no such call', 404)
            self.send(200, {'value': table[key](args)})
        except Refused as e:
            self.send(e.status, {'error': str(e)})
        except KeyError as e:
            self.send(400, {'error': f'missing {e}'})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print(f'{self.command} {key}: {type(e).__name__}: {e}', file=sys.stderr, flush=True)
            self.send(500, {'error': f'{type(e).__name__}: {e}'})

    def do_GET(self):
        url = urlsplit(self.path)
        query = dict(parse_qsl(url.query))
        if url.path == '/' and 'token' in query:
            if hmac.compare_digest(query['token'].encode(), self.token.encode()):
                # Straight on to /, so the token does not stay in the address bar.
                self.send(303, '', 'text/plain', Location='/', **{
                    'Set-Cookie': f'{COOKIE}={self.token}; HttpOnly; SameSite=Strict; Path=/; '
                                  f'Max-Age=31536000'})
                return
        if not self.allowed():
            self.send(401, 'Not signed in. Open the link printed by:\n\n'
                           '    docker exec $(cat .containername) /opt/ui.sh url\n', 'text/plain')
        elif url.path == '/':
            self.send(200, (HERE / 'web_ui.html').read_text(), 'text/html')
        elif url.path.startswith('/api/'):
            self.answer(GETS, url.path[5:], query)
        else:
            self.send(404, {'error': 'not found'})

    def do_POST(self):
        try:
            size = int(self.headers.get('Content-Length', ''))
        except ValueError:
            size = -1
        if not 0 <= size <= MAX_BODY:
            self.close_connection = True
            return self.send(413, {'error': 'bad request size'})
        raw = self.rfile.read(size)
        if not self.allowed():
            return self.send(401, {'error': 'not signed in'})
        if self.headers.get('X-SSR-UI') != '1':
            return self.send(403, {'error': 'missing header'})
        try:
            body = json.loads(raw or b'{}')
            assert isinstance(body, dict)
        except Exception:
            return self.send(400, {'error': 'the body is not a JSON object'})
        self.answer(POSTS, urlsplit(self.path).path.removeprefix('/api/'), body)


def main():
    if os.geteuid() != 0:
        sys.exit('web_ui.py must run as root inside the container; use /opt/ui.sh')
    Handler.token = load_token()
    server = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    server.daemon_threads = True
    print(f'web UI listening on port {PORT}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()

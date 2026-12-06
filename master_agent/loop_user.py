"""The evolutionary loop does not run as root. This module is how it stops.

monitor.py and strat_manager.py call drop() before doing anything else. From there on they,
the revision model and every tool it calls, the smoke tests and the strategies all run as
USER, which can write WRITABLE and nothing else under /opt, and cannot read the files that
are 0600/0700 to their owner: /opt/private, /opt/env.sh, /opt/.null_secret, /root.

Root keeps two jobs, neither of which takes input from the loop: prepare() (ownership of
WRITABLE) and, for a domain that sets ROOT_JOBS because its background jobs hold something
the loop must not (null's coin, numerai's keys and held-out targets), the keeper, which
restarts those jobs if they die. Every other domain's jobs run as USER too.

Everything is dropped at once, rather than only the strategies, because a root process that
handles files the loop can write is a way back to root: it follows planted symlinks and runs
planted git hooks. For the same reason, never run git as root inside /opt/strategies; use
`runuser -u strat -- git ...`.

Not covered: the emperor's self-revision pass, which edits code root runs, and manual
revisions done from the host. Off root (the host self-test) every function is a no-op.
"""
import os
import pwd
import re
import select
import subprocess
from pathlib import Path

USER = 'strat'
UID = 1100
RUN_DIR = Path('/opt/run')
WRITABLE = (RUN_DIR, Path('/opt/strategies'), Path('/opt/trades'))
DOMAIN_WRITABLE = {'dknfl': (Path('/opt/dknfl'),)}      # recorder data, for domains whose
                                                        # jobs run as USER (no ROOT_JOBS)
WRITABLE_FILES = (Path('/opt/strategy_state.json'), Path('/opt/live_strategy.json'))
GITCONFIG = Path('/etc/strat-gitconfig')     # root-owned: the loop's HOME is writable to it
_SECRET_ENV = re.compile(r'KEY|SECRET|TOKEN|AUTH|PASS', re.I)


def dropped():
    return os.geteuid() == UID


def prepare():
    """Create the user, and hand it the files it owns. Idempotent; root only."""
    if os.geteuid() != 0:
        return
    try:
        pwd.getpwnam(USER)
    except KeyError:
        subprocess.run(['useradd', '-m', '-u', str(UID), '-s', '/bin/bash', USER], check=True)
        # Public network settings, so price tools can read the chain. No identity: the loop
        # holds no signing key. Run as USER because its home is USER's to rearrange.
        subprocess.run(['runuser', '-u', USER, '--', 'env', f'HOME=/home/{USER}',
                        'stellar', 'network', 'add', 'pubnet',
                        '--rpc-url', 'https://mainnet.sorobanrpc.com',
                        '--network-passphrase', 'Public Global Stellar Network ; September 2015'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    GITCONFIG.write_text('[safe]\n\tdirectory = *\n'
                         '[user]\n\tname = strat\n\temail = strat@localhost\n')
    for path in WRITABLE_FILES:         # /opt itself is not writable, so they must exist
        if not path.exists():
            path.write_text('{}')
        os.chown(path, UID, UID, follow_symlinks=False)
    for top in WRITABLE + DOMAIN_WRITABLE.get(os.environ.get('DOMAIN'), ()):
        top.mkdir(parents=True, exist_ok=True)
        os.chown(top, UID, UID, follow_symlinks=False)
        # fwalk + dir_fd: a directory swapped for a symlink mid-walk is never followed.
        for _, dirs, files, fd in os.fwalk(top, follow_symlinks=False):
            for name in dirs + files:
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if st.st_uid != UID:
                        os.chown(name, UID, UID, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass


def drop():
    """Become USER, for good. A failure raises: the loop must never carry on as root."""
    if os.geteuid() != 0:
        return
    prepare()
    os.setgroups([])
    os.setresgid(UID, UID, UID)
    os.setresuid(UID, UID, UID)
    for k in [k for k in os.environ
              if _SECRET_ENV.search(k) and k not in ('OLLAMA_API_KEY', 'LLM_API_KEY')]:
        del os.environ[k]       # the revision model needs its own key and no other
    os.environ.update(HOME=f'/home/{USER}', USER=USER, LOGNAME=USER,
                      GIT_CONFIG_GLOBAL=str(GITCONFIG))


def strategy_env():
    """This process's environment without its credentials, for running a strategy."""
    return {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}


def start_keeper(tick, period=60):
    """Fork a root child that calls tick() every `period` seconds until this process ends.

    Returns the pipe end whose closing ends the child; keep a reference to it.
    """
    r, w = os.pipe()
    if os.fork() == 0:
        os.close(w)
        try:
            while not select.select([r], [], [], period)[0]:
                try:
                    tick()
                except Exception as e:
                    print(f'[keeper] background jobs unavailable ({e})', flush=True)
        finally:
            os._exit(0)
    os.close(r)
    return w

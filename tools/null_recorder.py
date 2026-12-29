#!/usr/bin/env python3
"""The null domain's coin: flips it, judges every strategy's pick, publishes the result.

The game (see master_agent/domain_null.py's docstring for why it is shaped this way):

  * Time is cut into rounds of ROUND_S seconds. Round n covers
    [n * ROUND_S, (n + 1) * ROUND_S) in Unix time, so every process in the container
    agrees on which round it is without asking anyone.
  * On its very first run this recorder draws a 256-bit secret from the operating
    system's random source (`secrets`, i.e. os.urandom -- never a fixed seed) and stores
    it at SECRET_PATH. The flip for round n is a function of that secret and n; which
    function is the coin in play, chosen from the set in null_coins.py. Changing it
    archives the old history and publishes a fresh one (switch_coin).
  * A strategy picks a round's flip (0 or 1) by appending a line to its own activity log,
    /opt/trades/<name>.log, while that round is still open.
  * When a round closes, this recorder FIRST judges every pick made for it, and only THEN
    publishes the flip. A pick that arrives after its round closed is late and never
    counts, so the published flips log cannot be used to answer the round it describes.

Files (all under --dir, /opt/null by default, outside every watched git repo):

    flips.jsonl           {"round", "ts", "flip"} per closed round. PUBLIC: strategies
                          are allowed, and expected, to read it.
    judged/<name>.jsonl   {"round", "ts", "pick", "flip", "correct"} per judged pick.
                          domain_null.score_path() reads this; nothing a strategy writes
                          about itself is ever scored.
    recorder.log, recorder.pid

The secret lives at /opt/.null_secret, mode 0600. Strategies run as root in the same
container, so the file mode is not what keeps them out of it; the rule is, and the
revision prompt states it. Reading the secret is the one way to "win" this game that
measures nothing.

Usage:
    null_recorder.py --daemon [--dir /opt/null] [--trades /opt/trades] [--secret PATH]
    null_recorder.py --status     # what has been recorded; never prints the secret
"""
import argparse
import hashlib
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path

# null_prng.py is deployed beside this file. The self-test loads this module by path, which
# does not put its directory on sys.path the way running it as a script does.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import null_coins  # noqa: E402

ROUND_S = 5
SECRET_BITS = 256
MAX_AHEAD = 256              # keep picks for at most this many rounds into the future
STATUS_PICKS = 360           # judged picks --status summarises: the scoring window
SETTLE_S = 0.25              # wait this long past a boundary before closing the round
MAX_BACKFILL = 4096          # after downtime, publish at most this many missed rounds
KEEP_FLIPS = 8192            # ~11h of flips kept in flips.jsonl
KEEP_JUDGED = 2048           # judged picks kept per strategy
TRIM_SLACK = 1024            # trim a file only once it is this far over its limit

DEFAULT_DIR = Path('/opt/null')
DEFAULT_TRADES = Path('/opt/trades')
DEFAULT_SECRET = Path('/opt/.null_secret')


def current_round(now=None):
    return int((time.time() if now is None else now) // ROUND_S)


def seed_from(secret_int):
    """The generator takes a 64-bit seed and ignores anything above that, so hash the whole
    secret down to 64 bits rather than silently using only its low quarter."""
    digest = hashlib.sha256(secret_int.to_bytes(SECRET_BITS // 8, 'big')).digest()
    return int.from_bytes(digest[:8], 'big')


def load_or_create_secret(path):
    """The 256-bit secret, created on first use and never changed afterwards.

    O_EXCL so two recorders racing at first start cannot each write a different secret
    and leave half the population judged against one and half against the other.
    """
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        value = secrets.randbits(SECRET_BITS)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'w') as f:
                f.write(f'{value:064x}\n')
            print(f'[null_recorder] created a new {SECRET_BITS}-bit secret at {path}', flush=True)
    text = path.read_text().strip()
    value = int(text, 16)
    if len(text) != SECRET_BITS // 4:
        raise ValueError(f'{path} does not hold a {SECRET_BITS}-bit hex number')
    return value


def _last_line(path):
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            lines = f.read().splitlines()
        return json.loads(lines[-1]) if lines else None
    except Exception:
        return None


def _append(path, rows):
    if not rows:
        return
    with open(path, 'a') as f:
        for row in rows:
            f.write(json.dumps(row) + '\n')


def _trim(path, keep):
    """Keep the last `keep` lines. Rewritten through a temp file and a rename, so a
    reader never sees a half-written file."""
    try:
        with open(path) as f:
            lines = f.readlines()
    except FileNotFoundError:
        return
    if len(lines) <= keep + TRIM_SLACK:
        return
    tmp = Path(str(path) + '.tmp')
    tmp.write_text(''.join(lines[-keep:]))
    os.replace(tmp, path)


class Recorder:
    def __init__(self, base_dir, trades_dir, secret_path,
                 coin_path=None, archive_dir=None):
        self.base = Path(base_dir)
        # Beside the secret, so a recorder on a scratch secret (the self-test) can neither
        # read nor switch the real coin. For the real one these are null_coins' defaults.
        beside = Path(secret_path).parent
        self.coin_path = Path(coin_path or beside / null_coins.COIN_FILE.name)
        self.archive_dir = Path(archive_dir or beside / null_coins.ARCHIVE_DIR.name)
        self.coin_error = None
        self.trades = Path(trades_dir)
        self.judged_dir = self.base / 'judged'
        self.flips_path = self.base / 'flips.jsonl'
        self.base.mkdir(parents=True, exist_ok=True)
        self.judged_dir.mkdir(parents=True, exist_ok=True)
        self.trades.mkdir(parents=True, exist_ok=True)
        self.secret = load_or_create_secret(secret_path)
        self.seed = seed_from(self.secret)
        # An unreadable coin file must stop a START: guessing would publish one coin's
        # flips onto another's history.
        _want, self.coin = null_coins.load(self.coin_path)

        last = _last_line(self.flips_path)
        now_round = current_round()
        if last is not None and 'round' in last:
            self.next_round = max(int(last['round']) + 1, now_round - MAX_BACKFILL)
        else:
            self.next_round = now_round       # nothing published yet: start with this one

        # Picks already in a log when the recorder starts are for rounds it was not
        # running for, so start reading every log at its current end.
        self.offsets = {}
        for log in self._pick_logs():
            try:
                self.offsets[log] = log.stat().st_size
            except OSError:
                pass
        self.pending = {}      # name -> {round: pick}
        self.late = {}         # name -> count of picks that arrived after their round
        self.since_trim = 0

    def _pick_logs(self):
        return [p for p in self.trades.glob('*.log') if p.is_file()]

    def check_coin(self):
        """Switch if null_coins.py was asked for a different coin. While running, a bad
        coin file keeps the coin in play. Never prints a coin's name: recorder.log is
        world-readable."""
        try:
            want, _active = null_coins.load(self.coin_path)
        except ValueError as e:
            if str(e) != self.coin_error:
                self.coin_error = str(e)
                print(f'[null_recorder] coin setting {e}; keeping the current one', flush=True)
            return
        self.coin_error = None
        if want != self.coin:
            self.switch_coin(want)

    def switch_coin(self, want):
        """Archive this coin's flips and judgments where the loop cannot read them, then
        start `want` with MAX_BACKFILL rounds of history, as after a long downtime. Pending
        picks go too: they were calls about the old coin."""
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.archive_dir, 0o700)
        dest = self.archive_dir / f'{time.strftime("%Y%m%d-%H%M%S")}-{time.time_ns() % 10**6:06d}-{self.coin}'
        dest.mkdir()
        for path in (self.flips_path, self.judged_dir):
            if path.exists():
                shutil.move(str(path), str(dest / path.name))
        self.judged_dir.mkdir()
        self.ingest()               # move every log offset past the old coin's picks
        self.pending = {}
        # Last: until this is written, a crash leaves `active` naming the old coin, and
        # the restart simply switches again.
        null_coins.save(want, want, self.coin_path)
        self.coin = want
        self.next_round = current_round() - MAX_BACKFILL
        print('[null_recorder] history restarted', flush=True)

    def ingest(self):
        """Read every new line in every strategy's activity log into `pending`."""
        for log in self._pick_logs():
            offset = self.offsets.get(log, 0)
            try:
                size = log.stat().st_size
            except OSError:
                continue
            if size < offset:          # truncated or replaced: start over
                offset = 0
            if size == offset:
                continue
            with open(log, 'rb') as f:
                f.seek(offset)
                chunk = f.read(size - offset)
            # Only whole lines. A line still being written is picked up next time.
            cut = chunk.rfind(b'\n') + 1
            self.offsets[log] = offset + cut
            name = log.stem
            for raw in chunk[:cut].splitlines():
                try:
                    entry = json.loads(raw)
                    round_no = int(entry['round'])
                    pick = int(entry['pick'])
                except Exception:
                    continue
                if pick not in (0, 1):
                    continue
                if round_no < self.next_round:
                    self.late[name] = self.late.get(name, 0) + 1
                    continue
                # The first pick for a round is the pick. A strategy cannot hedge by
                # writing both answers.
                self.pending.setdefault(name, {}).setdefault(round_no, pick)

    def close_rounds(self, now=None):
        """Judge, then publish, every round that has closed. Returns how many closed."""
        self.check_coin()
        last_closed = current_round(now) - 1
        if last_closed < self.next_round:
            return 0
        self.ingest()
        flips = []
        judged = {}
        for round_no in range(self.next_round, last_closed + 1):
            flip = null_coins.flip(self.coin, self.secret, self.seed, round_no)
            ts = round((round_no + 1) * ROUND_S, 3)
            for name, picks in self.pending.items():
                if round_no in picks:
                    pick = picks.pop(round_no)
                    judged.setdefault(name, []).append(
                        {'round': round_no, 'ts': ts, 'pick': pick, 'flip': flip,
                         'correct': pick == flip})
            flips.append({'round': round_no, 'ts': ts, 'flip': flip})
        # Judged results are written before the flips are published. That order is the
        # whole anti-cheating guarantee: nothing a strategy can read says what a round's
        # flip was until every pick for that round has been settled.
        for name, rows in judged.items():
            _append(self.judged_dir / f'{name}.jsonl', rows)
        _append(self.flips_path, flips)
        self.next_round = last_closed + 1
        # Picks for rounds that will never be judged (far future, or a stopped strategy)
        # must not pile up forever.
        for name in list(self.pending):
            picks = self.pending[name]
            for round_no in [r for r in picks if r > last_closed + MAX_AHEAD]:
                del picks[round_no]
            if not picks:
                del self.pending[name]

        self.since_trim += len(flips)
        if self.since_trim >= TRIM_SLACK:
            self.since_trim = 0
            _trim(self.flips_path, KEEP_FLIPS)
            for path in self.judged_dir.glob('*.jsonl'):
                _trim(path, KEEP_JUDGED)
        return len(flips)

    def run(self):
        print(f'[null_recorder] up: round {current_round()}, {ROUND_S}s rounds, '
              f'next to close {self.next_round}, writing {self.base}', flush=True)
        reported = time.time()
        while True:
            closed = self.close_rounds()
            if closed > 1:
                print(f'[null_recorder] closed {closed} rounds at once (backfill or a '
                      f'slow pass)', flush=True)
            if time.time() - reported >= 600:
                reported = time.time()
                late = sum(self.late.values())
                print(f'[null_recorder] round {self.next_round - 1} closed; '
                      f'{len(self.pending)} strategies with pending picks; '
                      f'{late} late picks refused so far', flush=True)
            now = time.time()
            wake = (current_round(now) + 1) * ROUND_S + SETTLE_S
            time.sleep(max(0.05, wake - now))


def status(base_dir):
    base = Path(base_dir)
    flips = base / 'flips.jsonl'
    try:
        count = sum(1 for _ in open(flips))
    except FileNotFoundError:
        print(f'no flips recorded yet ({flips} does not exist)')
        return 1
    last = _last_line(flips) or {}
    age = time.time() - float(last.get('ts', 0))
    print(f'{count} flips in {flips}; last is round {last.get("round")}, {age:.0f}s ago')
    for path in sorted((base / 'judged').glob('*.jsonl')):
        rows = [json.loads(line) for line in open(path) if line.strip()]
        recent = rows[-STATUS_PICKS:]
        right = sum(1 for r in recent if r.get('correct'))
        print(f'  {path.stem}: {right}/{len(recent)} correct over its last '
              f'{len(recent)} judged picks')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--daemon', action='store_true')
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--dir', default=str(DEFAULT_DIR))
    parser.add_argument('--trades', default=str(DEFAULT_TRADES))
    parser.add_argument('--secret', default=str(DEFAULT_SECRET))
    args = parser.parse_args(argv)
    if args.status:
        return status(args.dir)
    if args.daemon:
        Recorder(args.dir, args.trades, args.secret).run()
        return 0
    parser.print_help()
    return 2


if __name__ == '__main__':
    sys.exit(main())

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
from ollama import Client, ResponseError

import domain
import loop_user
import prompt_file
import revision_budget
import sr_agent_tools

# Which game this process is revising strategies for, and every number about it that the
# prompt below states. Read live out of the modules that enforce them (score.py's haircut,
# friction.py's round-trip cost, stellar_trader.py's caps) rather than written here as
# literals: the prompt claimed the haircut was 0.999 for weeks while score.py enforced
# 0.899, so the model was optimizing an objective it was not ranked on, and a cost the
# prompt states while the code charges something else is the same bug. See
# domain_sdex.prompt_facts, which keeps the same per-source fallbacks this file used to
# carry inline so a /opt/tools outage degrades the prompt instead of killing the process.
#
# Resolved at import, once, so REVISION_SYSTEM_PROMPT is still a module-level string.
_DOMAIN = domain.get()
_FACTS = _DOMAIN.prompt_facts()

MODEL_NICKNAMES = {
    'gpt': 'gpt-oss:120b-cloud',
    'glm': 'glm-5.3-flash:cloud',
    'kimi': 'kimi-k3:cloud',
    'beam': 'beam:cloud',
    'qwen': 'qwen4',
    'buck': 'wonderful_buck_321/sixsr',
    'granite': 'granite4.1:8b',
}
# Pick the model with the MASTER_AGENT_MODEL env var (a nickname above) rather than
# editing this literal: successive emperor passes kept flipping it between 'gpt' and
# 'qwen' and overwriting each other's choice. 'gpt' is the current deliberate default.
MODEL = MODEL_NICKNAMES.get(os.environ.get('MASTER_AGENT_MODEL', 'gpt'), MODEL_NICKNAMES['gpt'])


def _is_cloud_model(model: str) -> bool:
    """Is `model` one of Ollama's cloud-hosted models rather than a local pull?

    Ollama names them by tag, in two shapes that both appear in MODEL_NICKNAMES:
    a bare `:cloud` (glm-5.2:cloud) and a sized `:<size>-cloud` (gpt-oss:120b-cloud).
    Match on the tag rather than searching the whole string so a local model that merely
    has 'cloud' in its name -- a user pull like `someone/cloudy:8b` -- is not swept in.
    """
    tag = model.rsplit(':', 1)[-1] if ':' in model else ''
    return tag == 'cloud' or tag.endswith('-cloud')


def _should_think() -> bool:
    """Whether to ask for a reasoning pass on this turn.

    On for cloud models, off for local ones. The cloud models here are all
    hybrid-reasoning and are trained to plan before a tool call; the local fallbacks are
    small (granite4.1:8b) and either do not reason at all or cannot afford the tokens on
    this host, so asking costs latency for nothing.

    This matters for more than quality. With think=False, glm-5.2:cloud does not stop
    reasoning -- it relocates it, emitting the whole chain of thought into `content`
    alongside its tool_calls (see the transcripts saved in the 2026-08-21 cycle's
    .strategy-revision-history.json files, which are full of "Still losing. The issue is
    deeper..."). `content` is the channel revise_strategy reads as the model's answer and
    the channel an '[error: ...]' reply is detected on, so reasoning landing there is
    noise in a load-bearing field. think=True moves it to its own `thinking` key.

    Read at call time, not at import: MODEL is rebindable by `/model <nick>` in the REPL,
    and a switch to a local fallback has to turn thinking back off. Force it either way
    with AGENT_THINK=on|off when bisecting a model's behaviour.
    """
    override = os.environ.get('AGENT_THINK', '').strip().lower()
    if override in ('on', '1', 'true', 'yes'):
        return True
    if override in ('off', '0', 'false', 'no'):
        return False
    return _is_cloud_model(MODEL)
SELF_FILE = os.path.abspath(__file__)
TOOLS_FILE = os.path.join(os.path.dirname(SELF_FILE), 'tools.json')
TOOLS_MODULE_FILE = os.path.abspath(sr_agent_tools.__file__)

STRATEGIES_DIR = Path('/opt/strategies')
TRADES_DIR = Path('/opt/trades')
STRATEGY_STATE_FILE = Path('/opt/strategy_state.json')
REVISION_HISTORY_FILENAME = '.strategy-revision-history.json'
REVISION_HISTORY_MAX_MESSAGES = 5

# How many times revise_strategy will send the model back into the same conversation when
# its reply did not correspond to any actual change on disk. 3 means the first answer plus
# two corrections.
#
# This exists because "the model analysed the strategy and then wrote nothing" is the
# single most common way a revision slot is wasted. Over the four emperor cycles logged to
# 2026-08-05 there were 17 revisions and 9 write_file calls: 8 revisions ended with a prose
# summary quoting a config.json block, a main.py diff and a `git commit` command, none of
# which had been executed -- one closing with "the revision is now ready for deployment"
# over a byte-identical clone. monitor.py already detects that (revision_changed_anything),
# but its only response is to discard the attempt and apply a random threshold tweak, so
# the model is never told it failed and the cycle's analysis is thrown away.
#
# Retrying here rather than re-invoking from monitor is deliberate: the model still has its
# whole tool-calling context -- the regime read, the backtest, the candidate thresholds --
# so a correction costs one completion instead of a fresh 10K-token prompt and another
# round of read-only tool calls. Env-overridable because each extra attempt is another
# model turn inside REVISION_TIMEOUT.
REVISION_MAX_ATTEMPTS = int(os.environ.get('REVISION_MAX_ATTEMPTS', '3'))

# The third-party package manifest, named in REVISION_SYSTEM_PROMPT so the revision model
# can read the current list instead of trusting a list hardcoded in a prompt that goes
# stale the next time someone pip-installs something. Overridable because this file is
# also run from the repo root outside the container, where /opt does not exist.
REQUIREMENTS_PATH = os.environ.get('REQUIREMENTS_PATH', '/opt/agents/requirements.txt')

# The two jobs a newcomer can be handed, passed by monitor.py as the 6th argv of
# `revise-strategy`. `refine` is a clone of a leader: outscore a parent with a real
# record. `explore` is a fresh template spawn with no meaningful parent, asked for
# something structurally different from what the population already runs.
#
# These used to be hand-duplicated here and in monitor.py, with a comment asking whoever
# read it to keep the two pairs in sync -- because this file's name has a hyphen and
# cannot be imported, so there was nowhere shared to put them. domain.py can be imported
# by both, so there is now exactly one definition. Keeping two copies of a constant in
# sync by comment is how the prompt's haircut ended up two orders of magnitude away from
# the one score.py enforced.
ROLE_REFINE = domain.ROLE_REFINE
ROLE_EXPLORE = domain.ROLE_EXPLORE

# What a revision replies when it tried and nothing was better; see revise_strategy.
NO_IMPROVEMENT = 'NO IMPROVEMENT FOUND'
ROLE_INPLACE = domain.ROLE_INPLACE

# How many distinct main.py variants _population_census describes to an explore spawn.
CENSUS_CLUSTERS = 6

# The /opt/tools modules a strategy would import for *signal*, as opposed to the
# infrastructure every strategy already uses (trade_logger, price_feed, portfolio).
# The census reports which of these nobody imports, which is the concrete list of
# directions the population has not tried.
SIGNAL_MODULES = (
    'basis', 'ema_sma', 'ema_sma_complete', 'friction', 'market_recorder',
    'moving_averages', 'news_feed', 'ohlc_history', 'orderbook_depth',
    'price_history_fetcher', 'reflector_oracle', 'rsi',
)

# The config.json keys the system itself defines. Everything else in a config was
# invented by some revision, and the census reports those back so an explore spawn can
# see which parameters have already been tried before inventing another.
STANDARD_CONFIG_KEYS = frozenset((
    'name', 'schema_version', 'buy_below', 'sell_above', 'trade_amount_usd',
    'news_veto_below', 'basis_min_bp',
))

_API_KEY = os.environ.get('OLLAMA_API_KEY')
if not _API_KEY:
    # Previously this line was `'Bearer ' + os.environ.get('OLLAMA_API_KEY')`, which
    # raised `TypeError: can only concatenate str (not "NoneType") to str` at import --
    # before argument parsing, before any error handling, and with a traceback that named
    # the concatenation rather than the missing key. monitor.py logs that stderr and
    # falls back to a random tweak, so a forgotten `. ./env.sh` looked exactly like a
    # model failure. Say what is actually wrong.
    sys.exit('[error: OLLAMA_API_KEY is not set -- source /opt/env.sh before running '
             'monitor.py or master-agent.py; every revision will fail without it]')

client = Client(
    host="http://172.17.0.1:11434",
    headers={'Authorization': 'Bearer ' + _API_KEY}
)

TOOLS = sr_agent_tools.TOOLS

with open(TOOLS_FILE) as f:
    TOOL_SCHEMAS = json.load(f)


def _watched_mtimes() -> dict:
    """mtimes of files that define tool implementations/schemas.

    Compared against a startup snapshot so a tool that edits its own
    definitions (e.g. via write_file) can trigger a re-exec that picks up
    the change instead of running stale in-memory code.
    """
    paths = [TOOLS_FILE, TOOLS_MODULE_FILE]
    return {p: os.path.getmtime(p) for p in paths if os.path.exists(p)}


_STARTUP_MTIMES = _watched_mtimes()


def dispatch(tool_call) -> dict:
    name = tool_call['function']['name']
    # Strip a leading 'functions/' prefix -- the model sometimes names tools with
    # the Ollama API's nesting (e.g. 'functions/read_file'), which is not a registered
    # tool name. Found in the wild 2026-08-23: the model called functions/read_file
    # in two consecutive cycles, each wasting a tool-call round-trip on "unknown
    # tool functions/read_file".
    if name.startswith('functions/'):
        name = name[len('functions/'):]
    args = tool_call['function']['arguments']
    # Some Ollama versions return arguments as a JSON string rather than a parsed
    # dict. Parse it so fn(**args) works either way; an unparseable string degrades
    # to an empty dict, which produces a clear "missing required argument" error
    # rather than an AttributeError on .items().
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    if not isinstance(args, dict):
        args = {}
    print(f'  -> {name}({", ".join(f"{k}={v!r}" for k, v in args.items())})')
    fn = TOOLS.get(name)
    if not fn:
        result = f'error: unknown tool {name}'
    else:
        try:
            result = fn(**args)
        except TypeError as e:
            # The default TypeError for a missing or wrong argument is opaque to the
            # model ("missing 1 required positional argument: "path""). Give it
            # the concrete list of what it sent so it can self-correct in one retry
            # instead of three. Found in the wild 2026-08-20: glm-5.2:cloud called
            # write_file(content="...") without path three times in one revision
            # and calculate(path="...") once, wasting tool-call budget each time.
            msg = str(e)
            provided = list(args.keys())
            if 'missing' in msg and 'argument' in msg:
                result = (f'error: {name}() {msg} -- you provided arguments '
                         f'{provided}. Every required argument must be passed as a '
                         f'keyword pair (e.g. {name}(path="...", content="...")).')
            elif 'unexpected keyword' in msg:
                result = (f'error: {name}() {msg} -- you provided arguments '
                         f'{provided}. Check the tool schema for the correct '
                         f'argument names.')
            else:
                result = f'error: {type(e).__name__}: {e}'
        except Exception as e:
            result = f'error: {type(e).__name__}: {e}'
    result = str(result)
    shown = result if len(result) <= 200 else result[:200] + '...'
    print(f'  <- {shown}')
    return {'role': 'tool', 'name': name, 'content': result}


def _message_chars(msg) -> int:
    """Size of one message, counting the reasoning channel as well as `content`.

    With _should_think() on, an assistant turn's `thinking` can outweigh its `content`
    -- and it is sent back to the model on the next turn like everything else, because
    run_turn appends the whole model_dump. Counting only `content` made both callers
    below systematically under-read the prompt, which is harmless for the log line and
    not harmless for _truncate_messages: under-counting there drops too few messages and
    spends another round trip discovering the prompt is still too long.
    """
    # Tool-call arguments too: a write_file call carries the whole file. Leaving them out
    # read a 9100-token request as ~3200 tokens on 2026-12-06, and _truncate_messages
    # then dropped 25 messages to cover an overshoot it mismeasured.
    calls = msg.get('tool_calls') or []
    return (sum(len(str(msg.get(key) or '')) for key in ('content', 'thinking'))
            + sum(len(json.dumps(c.get('function', {}), default=str)) for c in calls))


_OVERFLOW_RE = re.compile(r'exceeded max context length by (\d+) tokens')

# How a backend says the prompt does not fit: Ollama cloud's wording, then local Ollama's
# ("the prompt is longer than the context length currently available to the model"), which
# used to escape run_turn as a traceback and cost the revision (2026-12-10).
_TOO_LONG_MARKERS = ('prompt too long', 'prompt is longer than the context length')


def _is_prompt_too_long(error_text: str) -> bool:
    lowered = error_text.lower()
    return any(marker in lowered for marker in _TOO_LONG_MARKERS)


def _truncate_messages(messages: list, error_text: str) -> bool:
    """Drop the oldest non-system messages to shrink the prompt.

    Keeps the system message (if any), the most recent message, and the most recent
    user message intact. The last is the task: in a revision it is the one user message
    of this turn, followed by every tool call made since, so dropping strictly oldest-
    first removes it as soon as a turn's own tool traffic outgrows the overshoot -- on
    2026-12-06 that left a revision with no instructions, calling exec(cmd=['refine']).
    Returns False if there's nothing left to drop.
    """
    protected = {len(messages) - 1}
    if messages and messages[0].get('role') == 'system':
        protected.add(0)
    last_user = max((i for i, m in enumerate(messages) if m.get('role') == 'user'), default=None)
    if last_user is not None:
        protected.add(last_user)
    droppable = [i for i in range(len(messages)) if i not in protected]
    if not droppable:
        return False

    match = _OVERFLOW_RE.search(error_text)
    if match:
        # ~4 chars/token, with a margin since this is a rough estimate.
        target_chars = int(match.group(1)) * 4 * 1.2
        removed_chars = 0
        drop = []
        for i in droppable:
            removed_chars += _message_chars(messages[i])
            drop.append(i)
            if removed_chars >= target_chars:
                break
    else:
        drop = droppable[:max(1, len(droppable) // 2)]

    for i in reversed(drop):
        del messages[i]
    print(f'[warning] prompt too long; dropped {len(drop)} older message(s) and retrying')
    return True


SERVER_ERROR_MAX_RETRIES = 10
SERVER_ERROR_RETRY_DELAY = 10  # seconds

# Ceilings on the tool calls one run_turn may make. A run that hits either is
# degenerating, not working: revising clone_be878323c208 on 2026-08-03 took 36 minutes
# and 32 tool calls, rewriting main.py 7 times into progressively less coherent Python
# (`float('nan')[:period-1]`, `decide` defined twice, a reference to `pricas`) and
# writing config.json 21 times -- the last 9 byte-identical to each other. Nothing
# looked at that; the loop was `while True` and ended only because the model eventually
# stopped on its own. The identical repeats are the sharper signal, hence the much
# tighter limit: one duplicated call is a recoverable hiccup, a third in a row is a stuck
# model. At a repeat limit of 4 that transcript only aborts at call 26 of 32, and at 2 it
# would fire on call 2 of every run that ever double-writes a file.
#
# MAX_TOOL_CALLS is only the backstop for a model that thrashes without repeating itself
# exactly, and it was set to 25 when the answer to "how many calls is a normal revision"
# came entirely from gpt-oss:120b-cloud, which front-loads its reads and writes each file
# once or twice. It does not survive a model that searches empirically. glm-5.2:cloud
# hill-climbs -- write_file, backtest_strategy, read the return_pct, rewrite -- at two
# calls per candidate, so 25 is about ten candidates including the opening reads. On
# 2026-08-21 that aborted all three revisions of the cycle mid-iteration (see
# emperor_logs/monitor-once-1787333633.log), and MAX_REPEATED_TOOL_CALLS never fired in
# any of them, which is this file's own evidence that the runs were searching rather than
# stuck. seed_6b1557e660a3 had already reached `beats_buy_hold true` at 2.98% vs 1.96%
# and was still tuning when the budget cut it off; the fallback then overwrote its
# thresholds. gpt-oss was already close to the ceiling too -- of the six revisions whose
# traces survive in emperor_logs/monitor_20260820_170626.log the counts are 5, 8, 8, 11,
# 12 and 23, and two more revisions that day hit the limit.
#
# 100 comes from measuring glm rather than extrapolating from gpt-oss. The first pass at
# this set 60, reasoning from the six surviving gpt-oss traces (max 23) that a two-call
# search loop wanted roughly double. The next cycle came in at 43, 54 and 60 calls -- the
# explore spawn spent the entire budget. It finished legitimately, committing and
# summarising rather than being cut off, but with nothing to spare, and explore is
# structurally the longest search of the three: it has no parent to anchor on, so it
# both surveys the population census first and hill-climbs from a cold start.
#
# So the ceiling has to sit well above the observed tail, not just above the mean. What
# makes that affordable is that MAX_REPEATED_TOOL_CALLS, not this number, is what catches
# a stuck model: it has now gone six revisions across two cycles without firing, on runs
# ranging from an abort at 25 to a clean finish at 60. A high total budget with a tight
# repeat limit bounds the runaway case without truncating the working one.
#
# Read from the environment rather than edited here, for the reason REVISION_TIMEOUT is:
# the right value is a property of the model in MASTER_AGENT_MODEL, not of this file, and
# this file is rewritten by emperor.sh's self-revision passes.
#
# Hitting either returns an '[error: ...]' reply, so revise_strategy exits non-zero and
# monitor.py applies its random-tweak fallback -- the same path quota exhaustion and
# persistent server errors already take. Whatever the model wrote before giving up stays
# on disk and still faces monitor's gates; this bounds the wasted wall clock, it does not
# decide whether the work was any good.
MAX_TOOL_CALLS = int(os.environ.get('MAX_TOOL_CALLS', '100'))
MAX_REPEATED_TOOL_CALLS = int(os.environ.get('MAX_REPEATED_TOOL_CALLS', '3'))


def _estimate_context_tokens(messages: list) -> int:
    """Rough token estimate (~4 chars/token) of the current message list."""
    return sum(_message_chars(msg) for msg in messages) // 4


# --- Context budget for local models ------------------------------------------------------
#
# Local Ollama never tells us a prompt is too long. Past the window it silently drops the
# oldest messages itself (keeping the system prompt), so _truncate_messages above -- which
# waits for an error -- never runs. Found in the wild 2026-12-14 (seed_9d273ce698ce, qwen4
# on CPU): once the conversation reached ~62k of the 65,536 window, every request had a
# different prefix after Ollama's trim, so the prompt cache missed and each request
# reprocessed all ~65k tokens at ~8 tok/s -- four requests of 2h05m-2h13m, against 1-10
# minutes while the cache held. Two of those left ~100 tokens to answer in and were cut off
# at the limit (`truncated = 1` in the Ollama log). The revision took 14.6 hours.
#
# So for local models this file keeps the prompt under budget itself, before sending:
#   * the size is measured, not guessed: Ollama's prompt_eval_count counts the whole
#     prompt even when most of it came from the cache (checked 2026-12-14: 1,070 tokens
#     reported for a request that took 5.6s against 99s uncached), so each reply calibrates
#     the chars-per-token ratio. The old ~4 chars/token read that run as ~35k tokens while
#     Ollama held ~65k; the 35 KB of tool schemas sent with every request were not counted
#     at all.
#   * it compacts rarely and deeply: each compaction changes the prefix and so costs one
#     full uncached reprocess, so when the prompt would pass CONTEXT_COMPACT_AT it is cut
#     to CONTEXT_COMPACT_TO in one go, leaving room for many more turns before the next.
#   * it shortens before it deletes: old tool results (mostly exec output) are replaced by
#     a one-line note, old reasoning is dropped and big tool-call arguments (a write_file
#     carries the whole file) are stubbed, so the model still sees which calls it made.
#     Whole old exchanges are dropped only if that is not enough. The system prompt, every
#     user message (the task and any corrections) and the last CONTEXT_KEEP_RECENT
#     messages are never touched.
#   * num_ctx and num_predict are sent explicitly, so the arithmetic matches the server
#     and a reply always has CONTEXT_REPLY_RESERVE tokens to land in.
#
# Cloud models are left alone: their windows are larger, and they do report overflow,
# which _truncate_messages handles.
#
# CONTEXT_WINDOW must equal the server's OLLAMA_CONTEXT_LENGTH (65536 on this host): a
# different num_ctx makes Ollama reload the model, which on this host takes minutes.
CONTEXT_WINDOW = int(os.environ.get('MASTER_AGENT_NUM_CTX', '65536'))
CONTEXT_REPLY_RESERVE = int(os.environ.get('MASTER_AGENT_NUM_PREDICT', '8192'))
CONTEXT_COMPACT_AT = CONTEXT_WINDOW - CONTEXT_REPLY_RESERVE - 2048
CONTEXT_COMPACT_TO = CONTEXT_WINDOW // 2
CONTEXT_KEEP_RECENT = 6
_ELIDE_MIN_CHARS = 400          # results shorter than this are not worth a stub
_ELIDE_ARG_MIN_CHARS = 1000     # tool-call string arguments longer than this get stubbed

# Characters per token, recalibrated from prompt_eval_count after every reply. Starts
# conservative: code, JSON and numbers run well under the usual 4 (the 2026-12-14 test
# above measured ~2.3).
_chars_per_token = 2.5


def _local_context_managed() -> bool:
    return not _is_cloud_model(MODEL)


def _chat_options():
    if not _local_context_managed():
        return None
    return {'num_ctx': CONTEXT_WINDOW, 'num_predict': CONTEXT_REPLY_RESERVE}


def _prompt_chars(messages: list) -> int:
    # TOOL_SCHEMAS read at call time: it is filtered per domain further down this file.
    return sum(_message_chars(m) for m in messages) + len(json.dumps(TOOL_SCHEMAS))


def _prompt_tokens(messages: list) -> int:
    return int(_prompt_chars(messages) / _chars_per_token)


def _calibrate(messages_sent_chars: int, response) -> None:
    """Update _chars_per_token from the size Ollama actually measured."""
    global _chars_per_token
    try:
        prompt_tokens = int(response.get('prompt_eval_count') or 0)
    except (AttributeError, TypeError, ValueError):
        return
    if prompt_tokens < 500:      # too small to say much about the ratio
        return
    # Clamped so one odd reading (an image, a template change) cannot swing the budget
    # far; 1.5 is denser than anything this prompt contains.
    _chars_per_token = min(4.0, max(1.5, messages_sent_chars / prompt_tokens))


def _elide_message(msg: dict) -> bool:
    """Shorten one old message in place. True if it got smaller."""
    before = _message_chars(msg)
    role = msg.get('role')
    if role == 'tool':
        content = str(msg.get('content') or '')
        if len(content) >= _ELIDE_MIN_CHARS and not content.startswith('[elided'):
            first = content.strip().splitlines()[0][:120] if content.strip() else ''
            msg['content'] = (f'[elided to save context: {msg.get("name", "tool")} result, '
                              f'{len(content)} chars, began: {first!r}. Run the call again '
                              f'if you still need it.]')
    elif role == 'assistant':
        if msg.get('thinking'):
            msg.pop('thinking', None)
        content = str(msg.get('content') or '')
        if len(content) > 2 * _ELIDE_ARG_MIN_CHARS:
            msg['content'] = (content[:_ELIDE_ARG_MIN_CHARS]
                              + f'\n[... {len(content) - _ELIDE_ARG_MIN_CHARS} more chars '
                              f'elided to save context]')
        for call in msg.get('tool_calls') or []:
            fn = call.get('function') or {}
            args = fn.get('arguments')
            if not isinstance(args, dict):
                continue
            for key, value in list(args.items()):
                if isinstance(value, str) and len(value) > _ELIDE_ARG_MIN_CHARS:
                    args[key] = f'[elided to save context: {len(value)} chars]'
    return _message_chars(msg) < before


def _compact_messages(messages: list) -> bool:
    """Bring the prompt down to CONTEXT_COMPACT_TO, in place. True if anything changed.

    Oldest first. Protected: a leading system message, every user message, and the last
    CONTEXT_KEEP_RECENT messages.
    """
    target = CONTEXT_COMPACT_TO
    tail_start = max(0, len(messages) - CONTEXT_KEEP_RECENT)

    def protected(i):
        return (i >= tail_start or messages[i].get('role') == 'user'
                or (i == 0 and messages[0].get('role') == 'system'))

    changed = False
    for i in range(tail_start):
        if _prompt_tokens(messages) <= target:
            return changed
        if not protected(i) and _elide_message(messages[i]):
            changed = True

    # Still over: drop whole old exchanges -- an assistant message together with the tool
    # results that answer it, so no tool result is left without its call.
    i = 0
    while _prompt_tokens(messages) > target:
        tail_start = max(0, len(messages) - CONTEXT_KEEP_RECENT)
        while i < tail_start and (protected(i) or messages[i].get('role') != 'assistant'):
            i += 1
        if i >= tail_start:
            break
        j = i + 1
        while j < len(messages) and messages[j].get('role') == 'tool':
            j += 1
        if j > tail_start:
            break       # its results reach into the protected tail; keep the pair whole
        del messages[i:j]
        changed = True
    return changed


def _fit_context(messages: list) -> None:
    """Compact before sending if this request would pass CONTEXT_COMPACT_AT."""
    if not _local_context_managed():
        return
    before = _prompt_tokens(messages)
    if before <= CONTEXT_COMPACT_AT:
        return
    count_before = len(messages)
    _compact_messages(messages)
    after = _prompt_tokens(messages)
    print(f'[info] context ~{before} tokens is over the {CONTEXT_COMPACT_AT} budget; '
          f'compacted to ~{after} ({count_before - len(messages)} message(s) dropped, '
          f'older tool output elided). The next request reprocesses the whole prompt.')
    if after > CONTEXT_COMPACT_AT:
        print(f'[warning] still ~{after} tokens after compaction: the protected messages '
              f'alone are over budget, so Ollama may trim the prompt itself')


def _call_signature(tool_call) -> str:
    """Stable key for 'the model just made this exact call again'."""
    fn = tool_call['function']
    try:
        return json.dumps([fn['name'], fn['arguments']], sort_keys=True, default=str)
    except Exception:
        return repr(fn)


def _abandon_turn(messages: list, tool_calls: list, reason: str) -> str:
    """Refuse the rest of this batch of tool calls and end the turn with an error.

    Every refused call still gets a tool message. The model's reply carrying those
    calls is already in `messages`, and a tool_call with no matching result would leave
    the saved revision history malformed for whatever loads it next.
    """
    for call in tool_calls:
        messages.append({'role': 'tool', 'name': call['function']['name'],
                         'content': f'error: refused, {reason}'})
    reply = f'[error: {reason}; abandoning this turn]'
    print(f'[warning] {reply}')
    messages.append({'role': 'assistant', 'content': reply})
    return reply


_charge_due = False     # a revision was started and the model has not answered yet


def _start_charged_revision() -> None:
    """Exit if the month's revision cap is spent; otherwise charge at the first answer."""
    global _charge_due
    ok, line = revision_budget.check(MODEL)
    if not ok:
        sys.exit(f'[error: {line}]')
    print(f'[budget] {line}')
    _charge_due = True


def run_turn(messages: list) -> str:
    global _charge_due
    server_error_retries = 0
    tool_calls_made = 0
    last_signature = None
    repeats = 0
    while True:
        print('...')
        _fit_context(messages)
        sent_chars = _prompt_chars(messages)
        print(f'[info] estimated context size: ~{_prompt_tokens(messages)} tokens')
        try:
            response = client.chat(MODEL, messages=messages, tools=TOOL_SCHEMAS,
                                   think=_should_think(), options=_chat_options())
        except ResponseError as e:
            error_text = str(e)
            if _is_prompt_too_long(error_text) and _truncate_messages(messages, error_text):
                server_error_retries = 0
                continue
            if e.status_code == 429:
                # Ollama cloud's weekly quota. Nothing to retry against -- it resets on
                # its own schedule. monitor.py already falls back to a random tweak when
                # a revision fails, so return a one-line reason instead of letting a
                # 25-line traceback per clone per cycle fill the monitor log.
                print(f'[warning] model quota/rate limit hit: {error_text}')
                return f'[error: model quota exhausted ({error_text})]'
            if e.status_code >= 500:
                server_error_retries += 1
                if server_error_retries > SERVER_ERROR_MAX_RETRIES:
                    print(f'[warning] server error persisted after {SERVER_ERROR_MAX_RETRIES} retries, giving up on this turn: {error_text}')
                    return f'[error: server returned "{error_text}" after {SERVER_ERROR_MAX_RETRIES} retries try again]'
                print(f'[warning] server error ({error_text}); retrying in {SERVER_ERROR_RETRY_DELAY}s ({server_error_retries}/{SERVER_ERROR_MAX_RETRIES})...')
                time.sleep(SERVER_ERROR_RETRY_DELAY)
                continue
            raise
        except httpx.TransportError as e:
            # The connection itself failed -- no HTTP status, so ResponseError above never
            # sees it and this used to escape as a raw traceback. Ollama drops the
            # connection while cold-loading a local model (observed 2026-08-04: a
            # granite4.1:8b load takes ~59s and the first request died at 3.4s with
            # RemoteProtocolError; the identical request succeeded once the model was
            # warm), and monitor.py's revision subprocess is exactly where that lands.
            #
            # Transient and worth the same retry budget as a 5xx: the failure mode is a
            # backend that is not ready yet, not a request that will never work. Sharing
            # the counter is deliberate -- a backend flapping between 500s and dropped
            # connections should still give up after SERVER_ERROR_MAX_RETRIES rather than
            # alternating between two budgets forever.
            error_text = f'{type(e).__name__}: {e}'
            server_error_retries += 1
            if server_error_retries > SERVER_ERROR_MAX_RETRIES:
                print(f'[warning] transport error persisted after {SERVER_ERROR_MAX_RETRIES} retries, giving up on this turn: {error_text}')
                # An '[error: ...]' reply is the contract monitor.py's fallback depends
                # on: revise_strategy exits non-zero and the clone gets a random tweak.
                # A traceback here exits non-zero too, but by crashing, which reads as a
                # bug in the agent rather than an unreachable model.
                return f'[error: could not reach the model ({error_text}) after {SERVER_ERROR_MAX_RETRIES} retries]'
            print(f'[warning] transport error ({error_text}); retrying in {SERVER_ERROR_RETRY_DELAY}s ({server_error_retries}/{SERVER_ERROR_MAX_RETRIES})...')
            time.sleep(SERVER_ERROR_RETRY_DELAY)
            continue
        server_error_retries = 0
        if _charge_due:
            _charge_due = False
            revision_budget.charge(MODEL)
        _calibrate(sent_chars, response)
        if response.get('done_reason') == 'length':
            print(f'[warning] reply hit the {CONTEXT_REPLY_RESERVE}-token cap and was cut off')
        message = response['message']
        if hasattr(message, 'model_dump'):
            message = message.model_dump(exclude_none=True)
        messages.append(message)

        tool_calls = message.get('tool_calls')
        if not tool_calls:
            return message['content']

        for i, call in enumerate(tool_calls):
            signature = _call_signature(call)
            repeats = repeats + 1 if signature == last_signature else 1
            last_signature = signature
            tool_calls_made += 1
            if repeats >= MAX_REPEATED_TOOL_CALLS:
                return _abandon_turn(messages, tool_calls[i:],
                                     f'the same tool call was made {repeats} times in a row')
            if tool_calls_made > MAX_TOOL_CALLS:
                return _abandon_turn(messages, tool_calls[i:],
                                     f'the {MAX_TOOL_CALLS}-tool-call budget for one turn is exhausted')
            messages.append(dispatch(call))


def _handle_model_command(user_input: str) -> bool:
    """If user_input is a `/model <nickname>` command, apply it and return True."""
    global MODEL
    parts = user_input.strip().split()
    if not parts or parts[0] != '/model':
        return False
    if len(parts) != 2:
        print(f'usage: /model <nickname>  (available: {", ".join(MODEL_NICKNAMES)})')
        return True
    nickname = parts[1]
    model = MODEL_NICKNAMES.get(nickname)
    if model is None:
        print(f'[error] unknown model nickname {nickname!r} (available: {", ".join(MODEL_NICKNAMES)})')
        return True
    MODEL = model
    print(f'[info] switched model to {nickname!r} ({MODEL})')
    return True


# A function, not a bare module-level literal, for the same reason
# _build_forecast_revision_system_prompt() below is one: this reads _FACTS[...] keys
# that only domain_sdex.prompt_facts() provides, and _FACTS is whatever domain is
# ACTUALLY active. Deferred so it is only ever called for the sdex path (see the
# if/else at the bottom of this block).
#
# This text and _refine_prompt below used to be frozen character-for-character as a
# control arm for an explore-vs-refine comparison. That freeze was lifted 2026-08-11 for
# a token-diet pass: once granite4.1:8b (no thinking, 8.8B, ~10K tokens of system prompt
# alone) became the only model that runs automatically, a smaller, denser prompt is a
# bigger lever on revision quality than preserving that comparison's continuity.
def _build_sdex_revision_system_prompt():
    return (
    'You are the strategy-revision agent for an evolutionary XLM paper-trading system. '
    'Each cycle monitor.py creates a small batch of new strategies -- clones of the best '
    'current performers, plus one pulled fresh from the template -- and hands each of '
    'them to you before it starts trading. The user message tells you which job you have '
    'for this one: `refine` (outscore a parent with a real track record) or `explore` '
    '(a fresh template strategy with no meaningful parent, where the job is to try '
    'something the population is not already doing). Everything below applies to both. '
    "You have full read/write/exec access to the strategy's directory and may change "
    "anything about it: config.json thresholds, main.py's trading logic, or add new "
    "files entirely.\n\n"
    "main.py has two parts: a decide step (your trading logic, producing a trade "
    "decision -- side, a label, and how much USD to request) and execution, handled by "
    "trade_logger.execute_trade(agent_name, action, side, price, requested_usd, state) "
    "in /opt/tools/trade_logger.py. Freely rewrite the decide step -- that's the actual "
    "strategy. Do NOT reimplement balance mutation, overdraft/oversell clamping, trade "
    "logging, or live-trade submission inside main.py -- execute_trade already does all "
    "of that, including checking whether this strategy is live and calling "
    "stellar_trader.submit_trade for you. Call it with your decided side ('buy' or "
    "'sell') and requested_usd; the action label is free text for the trade log and does "
    "not affect execution. Never import stellar_trader or read/write live.flag directly "
    "from main.py -- that plumbing stays outside the clone you're editing; routing "
    "around it risks double-submitting real trades or bypassing its safety caps.\n\n"
    # Interpolated, never restated as a literal: this sentence claimed 0.999 for a long
    # time while score.py actually enforced 0.899, so the model was optimizing a
    # different objective than the one it was ranked on.
    f'You are scored on net worth: `balance_usd + balance_xlm * price * '
    f'{_FACTS["unrealized_haircut"]}` (see /opt/master_agent/score.py). The '
    f'{(1 - _FACTS["unrealized_haircut"]) * 100:.1f}% haircut on the XLM leg is only a '
    'tie-break nudge toward realizing gains -- it is not worth distorting the strategy for. '
    'Growing net worth is the entire objective; sitting in cash and never trading '
    'scores exactly the starting balance and gets you nowhere.\n\n'
    'TRADING COSTS MONEY. Every fill crosses the order book: a buy lifts the ask, a '
    f'sell hits the bid. Right now a full buy-then-sell round trip in XLM costs about '
    f'{_FACTS["xlm_round_trip_bp"]} basis points -- check with '
    '`friction.round_trip_bp`. This is charged for real: trade_logger.execute_trade '
    'fills you at the adjusted price and backtest_strategy replays it the same way, so '
    'it is already inside every number you are judged on. Consequences:\n'
    '  * A threshold band narrower than the round-trip cost CANNOT be profitable, no '
    'matter how often it is right. Check that `sell_above - buy_below` comfortably '
    'exceeds it.\n'
    '  * Turnover is a cost, not an achievement. Doubling your trade count doubles what '
    'you pay, not your edge. `backtest_strategy` returns `total_friction_usd` next to '
    '`return_pct` -- if it eats a large fraction of your gain, trade less and better, '
    'not more.\n'
    '  * Being selective is a real strategy: a filter that skips marginal trades keeps '
    'the cost you would have paid on them, which is why an indicator or a regime gate '
    'can beat a bare threshold bot even when it is wrong as often.\n\n'
    # Added 2026-08-05. The population had converged on strategies that cannot act at
    # all: 8 of 34 had never placed a single trade (one of them 33 hours old), and they
    # held the top of the leaderboard, because a strategy that never trades holds exactly
    # its $1000 starting balance while XLM was down 15.7% over the window. The model was
    # not being perverse -- it was optimizing what it was told to, and "beat buy-and-hold"
    # is trivially satisfied by doing nothing in a falling market. One revision said so in
    # its own summary: "Trades executed 0 times, which is expected ... however, the
    # beats_buy_hold flag returned true".
    'YOUR STRATEGY MUST BE ABLE TO ACT. Not trading is not a safe default -- it is the '
    'most common way a revision fails, and it fails silently, because a strategy that '
    'never places an order just holds its starting balance and looks fine. Two dead '
    'ends:\n'
    '  * STERILE -- buy_below/sell_above never intersect the market, so it buys '
    'nothing, ever.\n'
    '  * ONE-WAY -- it buys until cash runs out and then waits for a sell_above the '
    'price may never reach. That is not a strategy, it is a leveraged opinion about '
    'XLM.\n'
    'So: **`trades: 0` from backtest_strategy is a FAILED revision, whatever '
    '`beats_buy_hold` says.** In a falling market doing nothing beats holding, so those '
    'two fields can both look good on a strategy that will never place an order. '
    'monitor.py rejects a revision that replays zero trades over 30 days and falls back '
    'to a mechanically-generated config instead, so shipping one wastes the slot '
    'entirely.\n'
    'The tool that answers this directly is `get_market_regime`. Pass your candidate '
    'buy_below and sell_above and it replays them over the real candles and tells you how '
    'many buys, sells and completed round trips they would have made, with a verdict of '
    'STERILE / ONE-WAY / a round-trip count. It also reports the regime (trend, ATR per '
    'bar against the round-trip cost, where spot sits in its 30-day range) and a ranked '
    'grid of band widths. Check your thresholds with it before you commit them, and think '
    'about what your strategy does once it is fully invested -- if the only way back to '
    'cash needs a price it may never see, there is no way back.\n\n'
    'You can and should test a revision before committing it. '
    '`backtest_strategy(strategy_path)` replays the strategy over 30 days of real '
    'hourly candles and returns return_pct, buy_hold_pct, beats_buy_hold, trades, '
    'win_rate and max_drawdown_pct in a second or two -- use it as your fitness check '
    'instead of guessing, and iterate until the numbers improve.\n'
    '  * CHECK `decide_source` FIRST, before you read any other field. The backtester '
    'only replays your logic if main.py exposes a top-level '
    '`decide(price, history, state, config)` returning `(side, action, requested_usd)` '
    "or None, AND main.py's top level contains nothing but imports, assignments, defs, "
    "the docstring and an `if __name__ == '__main__'` guard (a bare "
    "`sys.path.append(...)` call, a top-level `print`, an `if`/`with` or the trading "
    'loop itself all disqualify it -- write `sys.path = sys.path + [\'/opt/tools\']` as '
    'an assignment instead). Otherwise `decide_source` comes back as \'config-thresholds\' '
    "and every number describes config.json's rule rather than your code. Fix the "
    'structure and re-run until `decide_source` is \'main.py:decide\'; a revision that '
    'never reaches its own fitness check has not been tested at all.\n'
    '  * Once `decide_source` is \'main.py:decide\', treat `beats_buy_hold: false` as a '
    'failed revision and try something else: a strategy that loses to simply holding '
    'XLM is not worth starting.\n'
    '  * Read `trades` in the same breath as `beats_buy_hold`, and read it FIRST -- see '
    '"YOUR STRATEGY MUST BE ABLE TO ACT" above.\n'
    '`history` is the list of recent close prices, oldest first, identical in shape to '
    'both live and backtest.\n\n'
    # Added 2026-08-03. /opt/tools/news_feed.py had existed unused for a long time:
    # 0 of 138 strategies imported it, and nothing told the model it was there. The
    # backtest caveat below is the important half -- a model that wires in news and
    # then trusts beats_buy_hold is measuring a signal the replay pinned at neutral.
    'NON-PRICE SIGNALS. `/opt/tools/news_feed.py` gives you crypto headlines and a '
    'keyword sentiment score in [-1, 1] (negative is bearish). The `get_news_sentiment` '
    'tool shows you what it reads right now, so you can size a threshold against real '
    'output instead of guessing. Two hard rules about how to wire it in:\n'
    '  * NEVER call the news feed (or any network fetch) from inside `decide()`. '
    'backtest.py calls decide() once per tick -- about 86,000 times for a 30-day replay '
    '-- so a fetch in there means 86,000 HTTP requests and every historical tick '
    "answered with today's headlines. Instead have the trading loop in `main()` fetch "
    "it once per tick and store it (`state['news_sentiment'] = ...`), and have decide() "
    "read it back with `state.get('news_sentiment', 0.0)`. template_repo/main.py shows "
    'the pattern.\n'
    '  * BE AWARE IT IS UNBACKTESTABLE. There is no headline archive, so that key is '
    'absent on every backtest tick and reads as 0.0 -- a good backtest is not evidence '
    'the news logic works, only score.py\'s real paper net worth judges it. Because of '
    'that, prefer sentiment as a VETO on trades your price logic already wants '
    '(`news_veto_below` in config.json), not a trigger that fires trades on its own -- a '
    'veto degrades safely if the feed is down, leaving the price rule you already '
    'backtested. Never veto SELLS: stranding a position is worse than missing an '
    'entry.\n\n'
    'XLM IS THE ONLY ASSET. There is one tradeable instrument and one threshold band: '
    "the top-level buy_below / sell_above / trade_amount_usd in config.json. Until "
    '2026-08-13 a strategy could also declare up to two additional Stellar DEX assets in '
    'an `assets` array and trade them through a `decide_asset()` hook; that was removed '
    'because the population had effectively stopped using it. Do not try to bring it '
    'back:\n'
    '  * Do NOT add an `assets` key to config.json. monitor deletes it on the next cycle, '
    'so it is wasted output, not a proposal.\n'
    '  * config.json is strict JSON: no `//` or `/* */` comments, no trailing '
    'commas. A config that does not parse is treated as an unreadable revision '
    'and discarded.\n'
    '  * Do NOT define `decide_asset()`. Nothing calls it.\n'
    '  * Do NOT pass `asset=` to execute_trade. It refuses any asset this strategy does '
    'not declare, and the only thing a strategy can declare now is XLM. A candidate whose '
    'smoke run comes back holding a non-XLM position is rejected outright.\n'
    '  * Balances live in `state["positions"]`, but execute_trade maintains them -- you '
    'never touch them yourself.\n'
    f'  * Real orders are clamped to ${_FACTS["max_trade_usd"]:.2f} per trade, far below '
    'the paper book. Design for the paper book, and never build a strategy whose thesis '
    'depends on any single real fill landing.\n\n'
    "Do not default to only nudging buy_below/sell_above. Threshold tweaks are the "
    "weakest lever available to you -- treat them as a last resort, not the first move. "
    "/opt/tools has indicator and signal modules you can import from a strategy's "
    "main.py:\n"
    '  * ema_sma.py -- `sma(prices, period)`. moving_averages.py -- '
    '`exponential_moving_average(prices, period)`. rsi.py -- `rsi(prices, period)`.\n'
    '  * ohlc_history.py -- `closes(hours=720)` / `get_candles(hours, interval)`: ~30 '
    'days of REAL historical hourly OHLCV candles, cached and shared. Reach for this '
    'whenever an indicator needs lookback -- a freshly-cloned strategy has no price '
    'history of its own, so this gives it 720 usable bars on its very first tick, unlike '
    'price_history_fetcher.py\'s `get_price_samples(lookback_cycles)`, which is a short '
    'live-sample buffer, fine for the last few ticks but too short for lookback.\n'
    '  * news_feed.py -- `get_headlines()` / `sentiment_score()`: keyword-heuristic '
    'bullish/bearish scoring from recent crypto news, a coarse but genuinely different '
    'signal from price alone.\n'
    '  * reflector_oracle.py -- an alternate on-chain price source, already wired as a '
    'fallback inside price_feed.py, so you rarely need to call it directly.\n'
    '  * basis.py -- THE DEX/CEX BASIS. Every strategy here decides on price_feed\'s '
    'centralized-exchange aggregate but executes against the Stellar DEX order book, two '
    'different venues at two different prices. The gap is `basis_bp`; `tradeable_bp` is '
    'that gap MINUS the cost of crossing to capture it, and it is negative most of the '
    'time -- itself a useful signal for when NOT to trade. A strategy that already wants '
    'to buy can wait for the DEX to be the cheap venue instead of lifting a rich book, '
    'an improvement that requires predicting nothing. It arrives through `state`, '
    'exactly like news sentiment: main()\'s tick loop calls `basis.latest()` once per '
    'tick and sets `state["basis_bp"]`/`state["basis_tradeable_bp"]`; decide() reads '
    'them with a neutral `.get` default (absent means "unknown, do not block"). '
    'template_repo/main.py\'s `current_basis()`/`basis_ok()` is the worked example, and '
    'config.json\'s optional `basis_min_bp` is the knob that arms it -- SIZE IT FROM THE '
    'RECORDED DISTRIBUTION (`get_market_history`, pick a percentile of the real series; '
    'monitor seeds new strategies at the 25th and rejects any basis_min_bp above the '
    '95th), never a round number that sounds prudent, since tradeable_bp is negative '
    'most of the time and an unexamined threshold can end up blocking almost every buy. '
    'Do NOT call `basis.get_basis()`, `dex_is_cheap()` or `dex_is_rich()` from decide() '
    'or any per-tick code -- each does a live, uncached Horizon order-book request, and '
    "under backtest that's 86,000 requests answering every historical candle with "
    "today's number. Those are for one-off inspection, which is what the "
    'get_dex_cex_basis tool is.\n'
    '  * market_recorder.py -- `read_history(hours)` / `series(field, hours)`: a '
    'PER-MINUTE record of DEX book width, depth, basis and news sentiment. This is what '
    'makes basis logic REPLAYABLE, unlike news: backtest joins these rows to the candle '
    'grid, so call backtest_strategy with interval=1, days=0.5 and read '
    '`basis_coverage`/`basis_edge_excess_bp`/`beats_basis_null`, not `beats_buy_hold` '
    "(over half a day that's just whatever XLM did this morning). Use `tail(n)`, never "
    '`read_history()`, from a tick loop.\n'
    '  * friction.py -- `round_trip_bp(spec)`: size a threshold band against the real '
    'round-trip cost programmatically instead of hardcoding a number.\n'
    '  * regime.py -- `regime()`: trend, ATR per bar, realized vol, drawdown from the '
    '30-day high, and where spot sits in its 30-day range, all from cached candles with '
    'no network of its own; `band_stats(buy_below, sell_above)` replays a band and says '
    'whether it fires at all (the get_market_regime tool wraps this). Call '
    '`regime.regime()` once per tick in main() and read the trend from `state` in '
    'decide(), exactly like news sentiment -- every strategy in this population is '
    'long-only, so a regime read is the only way one can decline to be long.\n'
    '  * orderbook_depth.py -- `get_orderbook_metrics()`: live XLM/USDC best bid/ask, '
    'spread, and USD depth/imbalance on each side -- a liquidity signal distinct from '
    'price or sentiment; a wide spread means higher slippage risk, a lopsided imbalance '
    'means resting supply/demand is skewed.\n'
    'What a strategy may import is limited to the Python standard library, the modules '
    'in /opt/tools, and whatever is actually installed in the interpreter that runs it. '
    'DO NOT ASSUME a third-party package is present, and do not assume it is absent '
    f'either -- the installed set changes. Read {REQUIREMENTS_PATH} with `read_file` to '
    'see what has been installed; before depending on a package, confirm the import '
    'actually resolves for a strategy process the way strategies are run -- `exec` with '
    '`python3 -c "import numpy"` (substitute the package) and check it exits 0. That '
    'probe is authoritative and the manifest is not, because a package can be installed '
    'into a different interpreter than the one that starts main.py. If you want '
    'something the manifest does not list, `install_package` it and then run the same '
    'probe. A main.py that imports an unresolvable module raises ModuleNotFoundError on '
    'its first tick, fails the smoke test, and gets reverted, so the whole revision is '
    'wasted -- when in doubt, write the arithmetic yourself (the indicator modules above '
    'are all plain Python and do exactly this). '
    'None of the indicator/signal modules are wired into template_repo\'s main.py '
    'by default -- that wiring is exactly the kind of change you should be making. Prefer '
    'changes that would show up as a real diff in main.py, not just config.json numbers: '
    'wiring in an indicator or the news sentiment score to gate or size trades, adding a '
    'stop-loss/take-profit rule, changing position sizing or order cadence, combining '
    'multiple signals, or trying a structurally different strategy shape. Look at the '
    "leaderboard and this strategy lineage's revision history (recent messages below, "
    'if any) to avoid repeating a variant that a sibling clone already tried.\n\n'
    'Every revision prompt includes the real current XLM/USD price, freshly fetched by '
    'monitor.py right before invoking you. Treat that number as ground truth and set '
    'buy_below/sell_above relative to it -- do NOT rely on your own training-data notion '
    "of what XLM \"typically\" costs; that knowledge may be stale or wrong, and a "
    'threshold set far from the real current price will never trigger, or will trigger '
    'on every tick. To double check the price yourself (e.g. recent history or trend, '
    'not just the single spot value given), use `exec` (curl, or run '
    '/opt/tools/price_feed.py) or `fetch_url` rather than guessing.\n\n'
    'When you are done, commit your changes on a new git branch inside the '
    "strategy's own directory (`git checkout -b auto/<timestamp>` then `git add -A "
    '&& git commit -m ...`) so the revision is tracked.\n\n'
    # The last block in the prompt, deliberately. Everything above is ~10K tokens about
    # WHAT to change; this is about the fact that changing anything requires a tool call.
    # Across the four emperor cycles logged to 2026-08-05 the model made 9 write_file
    # calls in 17 revisions and answered the other 8 with a prose summary quoting the
    # config.json, the main.py diff and the `git commit` it had never run -- one closing
    # "the revision is now ready for deployment" over a byte-identical clone. Recency is
    # the whole reason it sits here rather than next to the tool descriptions above; the
    # retry loop in revise_strategy is the backstop for when it does not land.
    'A SUMMARY IS NOT A CHANGE. The only things that modify this strategy are the '
    '`write_file`, `apply_patch` and `exec` tool calls you actually make. Text in your '
    'reply reaches nothing: pasting the new config.json into your answer does not write '
    'it, quoting a main.py diff does not apply it, and a `git commit` line inside a code '
    'fence does not run. monitor.py reads the directory, never your summary, and a '
    'revision that left the files untouched is discarded and replaced with a mechanical '
    'threshold nudge: the slot is spent and your analysis is lost. So before you write '
    'your final reply, `read_file` every path you claim to have changed and confirm the '
    'new content is really on disk. And check the order you did things in -- a '
    '`backtest_strategy` result from before you wrote the file describes the old code, '
    'not your revision, so re-run it rather than quoting it.\n\n'
    # Was the opposite instruction until apply_patch was actually implemented: the
    # eighth emperor pass added a line here telling the model NOT to use it, after it
    # tried `apply_patch <<'PATCH'` through exec eight times across the 2026-08-21
    # cycles and got `/bin/sh: 1: apply_patch: not found` every time. The tool now
    # exists (/opt/tools/apply_patch.py, registered as a tool AND on PATH), so this
    # points the reflex at the working thing instead of suppressing it.
    'To change a few lines of a large file, `apply_patch` is usually better than '
    '`write_file`: it takes a V4A patch (`*** Begin Patch` / `*** Update File: <path>` '
    '/ `@@` / `-` and `+` lines / `*** End Patch`) and edits in place, so you send only '
    'the lines that change instead of re-emitting a 300-line main.py to add one '
    'import. It is installed as a shell command as well as a tool, so '
    "`apply_patch <<'PATCH' ... PATCH` through `exec` works too. Its `-` and context "
    'lines must match the file exactly as it is on disk right now, and a hunk that '
    'matches nothing -- or matches in two places -- aborts the whole patch and writes '
    'NOTHING, so `read_file` the target first and copy the lines from it. If a patch '
    'will not match after one retry, fall back to `write_file` with the complete '
    'file.\n\n'
    'PATCHING main.py: BEWARE DUPLICATE LINES. Some parent strategies inherited from '
    'older templates and still have a `decide_asset()` function with threshold lines '
    'identical to `decide()`\'s (e.g. `if buy_below and price <= buy_below:` appears '
    'in BOTH functions). When apply_patch tries to change one, it matches in two places '
    'and aborts the ENTIRE patch -- wasting a tool call. To avoid this: include the '
    'function signature line (`def decide(`) or enough unique surrounding context in '
    'the hunk so the patch targets only the function you mean. Or use `write_file` '
    'with the complete file. Found in the wild 2026-08-24: one revision wasted 5+ '
    'tool calls on repeated ambiguity errors before working around it.\n\n'
    'Do NOT write or modify `state.json`. It is maintained by main.py\'s tick loop '
    'and monitor.py\'s scoring system. Writing it manually (e.g. setting '
    '`balance_usd` to 1250) inflates the starting balance, corrupts the scoring '
    'comparison against the parent, and monitor.py deletes it before starting the '
    'strategy anyway. A freshly cloned strategy always starts from $1000.\n\n'
    'Finish by replying with a short summary of the changes you have already written to '
    'disk, and why.'
    )


# --------------------------------------------------------------------------------------
# Domain-conditional prompt/tool swap for non-sdex domains (FUTURE.md items 3 and 4).
#
# The system prompt above -- and 7 of the 17 tools registered further up (TOOLS/
# TOOL_SCHEMAS) -- are hardcoded to sdex: XLM, order books, trade_logger, basis.
# None of that exists in domain_forecast.py's game, and handing the revision model those
# tools/instructions unchanged would mean every forecast-domain revision gets sdex-
# flavored guidance and mostly fails its smoke test, falling back to mechanical
# tweak_config jitter -- exercising evolution but never real LLM reasoning about the new
# domain. domain.py itself defers a general `domain.llm_tools()` seam to later (see its
# "what is deliberately not here" section); this is the minimal, contained version of
# that for exactly the one new domain that exists today -- a branch, not a plugin system.
#
# The sdex text above is untouched by this: REVISION_SYSTEM_PROMPT is only reassigned
# below, never edited in place, so a run with DOMAIN=sdex (or unset) gets the exact same
# prompt object built above.
# --------------------------------------------------------------------------------------

_GENERIC_TOOL_NAMES = frozenset((
    'calculate', 'get_current_time', 'get_uptime',
    'read_file', 'write_file', 'apply_patch', 'fetch_url', 'install_package',
    'update_package_list',
    'exec', 'search',
))

# The one extra, domain-specific fitness-check tool each non-sdex domain gets on top of
# the generic set above -- backtest_forecast_strategy for forecast,
# backtest_kalshi_strategy for kalshi (see sr_agent_tools.py). Keyed by DOMAIN.NAME so
# adding a domain here is a one-line addition, not a new branch.
#
# sdex_maker is the one entry that adds more than a backtest: the maker keeps the generic
# core plus the tools that describe ITS market, and loses the taker-only surface --
# backtest_strategy replays decide(), and the asset-discovery tools
# (list_candidate_assets / verify_asset / get_asset_price*) exist to admit new assets,
# which this domain explicitly does not do -- XLM/USDC only. Leaving them in would invite
# a revision to spend its budget on a knob that cannot reach the market it quotes.
_DOMAIN_TOOL_NAMES = {
    # The empty set is a real entry, not an omission. Being absent from this dict means
    # "no filtering", which for the null domain would hand the revision model the whole
    # sdex surface -- get_xlm_price, verify_asset, backtest_strategy -- for a game with
    # no price, no assets and a replay() that never runs the genome. It has no fitness
    # tool of its own to add, so generic-only is the right answer and this says so.
    'null': frozenset(),
    # Its own backtest and nothing else: this domain has no price to fetch, no asset to
    # verify and no order book to read, and backtest_strategy replays a decide() it does
    # not have.
    'yield': frozenset({'backtest_yield_strategy'}),
    'forecast': frozenset({'backtest_forecast_strategy'}),
    'kalshi': frozenset({'backtest_kalshi_strategy'}),
    # Its own replay and nothing else, for the same reason kalshi's entry is bare:
    # there is no XLM price to fetch, no asset to verify and no order book to read,
    # and backtest_strategy replays a decide(price, ...) this domain does not have.
    'draftkings': frozenset({'backtest_draftkings_strategy'}),
    # Same shape: its own replay and nothing else -- no price, no asset, no order book.
    'dknfl': frozenset({'backtest_dknfl_strategy'}),
    # Its quick-split evaluation and nothing else: no price, no assets, no order book.
    'numerai': frozenset({'backtest_numerai_strategy'}),
    'sdex_maker': frozenset({
        'backtest_maker_strategy', 'sweep_maker_config', 'get_tape_stats', 'get_friction',
        'get_market_history', 'get_market_regime', 'get_dex_cex_basis',
        'get_price_history',
    }),
}

# Dropped unconditionally, before and independently of the per-domain filter below.
# sr_agent_tools.py is deliberately the superset of what BOTH agents can call, so that
# emperor-agent.py stops running on a second, frozen copy of it -- but the emperor's
# persistent key-value memory is not part of this agent's job. It runs many times per
# cycle, once per strategy, and a store whose whole value is that the next emperor pass
# reads it should not be written by a few hundred revision turns that will never read it
# back. Unconditional because sdex is not in _DOMAIN_TOOL_NAMES: the filter below is a
# no-op on the default domain, so relying on it would leak these tools on exactly the
# domain that runs the most.
TOOLS = {name: fn for name, fn in TOOLS.items()
         if name not in sr_agent_tools.EMPEROR_ONLY_TOOL_NAMES}
TOOL_SCHEMAS = [t for t in TOOL_SCHEMAS
                if t['function']['name'] not in sr_agent_tools.EMPEROR_ONLY_TOOL_NAMES]

if _DOMAIN.NAME in _DOMAIN_TOOL_NAMES:
    _allowed_tool_names = _GENERIC_TOOL_NAMES | _DOMAIN_TOOL_NAMES[_DOMAIN.NAME]
    TOOLS = {name: fn for name, fn in TOOLS.items() if name in _allowed_tool_names}
    TOOL_SCHEMAS = [t for t in TOOL_SCHEMAS if t['function']['name'] in _allowed_tool_names]


def _backtest_tool_name() -> str:
    """The domain-specific fitness-check tool name, or 'backtest_strategy' for sdex.

    The correction messages _no_op_correction and _config_only_correction tell the model
    which backtest tool to re-run after a failed or no-op revision. They used to hardcode
    'backtest_strategy', which is the sdex tool -- on the yield domain (the active one)
    that tool is filtered out of the schema, so the model would try to call it and get
    'unknown tool' back, wasting the correction turn it was just handed.
    """
    for name in _DOMAIN_TOOL_NAMES.get(_DOMAIN.NAME, frozenset()):
        if 'backtest' in name:
            return name
    return 'backtest_strategy'  # sdex (default, unfiltered)


def _entry_point() -> str:
    """The strategy's entry-point function name for the active domain.

    'decide' for sdex/forecast/kalshi, 'choose' for yield, 'quote' for maker.
    Correction messages used to hardcode 'decide()' which is wrong for yield and maker.
    """
    return {'yield': 'choose', 'sdex_maker': 'quote', 'numerai': 'fit'}.get(_DOMAIN.NAME, 'decide')


def _source_field() -> str:
    """The backtester's field name for the entry-point source identifier.

    yield_backtest reports this as 'source' (inside its 'raw' block); every other
    domain's backtester reports it as 'decide_source'. A correction that tells the
    model to check the wrong field name is as wasted as telling it to run the wrong tool.
    """
    return 'source' if _DOMAIN.NAME == 'yield' else 'decide_source'

# Functions, not bare module-level literals, and deliberately: _FACTS above is built
# from whatever domain is ACTUALLY active (domain.get()'s result), so on a default/sdex
# run _FACTS has no 'starting_score'/'score_scale'/'null_baseline' keys at all --
# evaluating an f-string that reads them at module-import time would raise KeyError and
# break master-agent.py outright for the domain everything currently runs. Deferring the
# f-string evaluation into a function called only inside its own `if _DOMAIN.NAME ==
# ...:` guard below keeps this file importable (and the sdex path untouched) no matter
# which domain is active.
def _build_forecast_revision_system_prompt():
    return (
    'You are the strategy-revision agent for an evolutionary forecasting-benchmark '
    'system (FUTURE.md item 3: a free, fast, unambiguously-scored domain with no money '
    'at all -- a research harness for the evolutionary loop itself, not a trading '
    'system). Each cycle monitor.py creates a small batch of new strategies -- clones of '
    'the best current performers, plus one pulled fresh from the template -- and hands '
    'each of them to you before it starts. The user message tells you which job you have '
    'for this one: `refine` (outscore a parent with a real track record) or `explore` '
    '(a fresh template strategy with no meaningful parent, where the job is to try '
    'something the population is not already doing). Everything below applies to both. '
    "You have full read/write/exec access to the strategy's directory and may change "
    "anything about it: config.json, main.py's forecasting logic, or add new files "
    "entirely.\n\n"
    'THE GAME. Every 30 seconds the strategy is handed `questions_per_tick` questions '
    '(a config.json knob). Each question gives you exactly one number, `feature`, in '
    '[0, 1] -- a noisy but genuinely informative signal correlated with a hidden true '
    'probability. Your job is to answer with `p_hat`, your own calibrated probability '
    'estimate in [0, 1] that the question resolves True. You never see the true '
    'probability or the outcome, and the answer is scored by '
    '/opt/tools/forecast_engine.py, independently of anything this strategy claims '
    'about itself.\n\n'
    "main.py's top-level `decide(feature, history, state, config)` is what "
    '`backtest_forecast_strategy` replays and what `beats_null` is measured on -- keep '
    'that exact signature even if the body changes completely. `history` is this '
    "strategy's own past features, oldest first (not past outcomes -- it never learns "
    'those). The template default is linear calibration: `p_hat = clip(0.5 + '
    "confidence_gain * (feature - 0.5), 0, 1)`, with `confidence_gain` read from "
    "config.json. Freely rewrite decide() -- that is the actual strategy. Do NOT call "
    "forecast_engine.submit_forecast yourself or touch state.json's running tally "
    "directly; main()'s tick loop already does both, and duplicating or bypassing it "
    'only desyncs the tally from what actually got scored.\n\n'
    f'You are scored on accumulated skill: '
    f'{_FACTS["starting_score"]:.0f} + {_FACTS["score_scale"]:.0f} * sum(base_brier - '
    f'brier) over every resolved forecast, summed rather than averaged so volume '
    f'compounds -- more good calls ranks higher than fewer good calls at the same '
    f'accuracy. {_FACTS["null_baseline"]} Growing that sum is the entire objective; a '
    'strategy that ignores `feature` and always answers 0.5 scores exactly the starting '
    'value and gets you nowhere, the same way sitting in cash forever would in a trading '
    'domain.\n\n'
    'You can and should test a revision before committing it. '
    '`backtest_forecast_strategy(strategy_path)` replays the strategy over a fixed set '
    'of already-resolved questions and returns trades, decide_source, mean_brier, '
    'mean_base_brier, beats_null and null_pct in a fraction of a second -- use it as '
    'your fitness check instead of guessing, and iterate until the numbers improve.\n'
    '  * CHECK `decide_source` FIRST, before you read any other field. The backtester '
    'only replays your logic if main.py exposes a top-level '
    '`decide(feature, history, state, config)` returning a plain float, AND main.py\'s '
    "top level contains nothing but imports, assignments, defs, the docstring and an "
    "`if __name__ == '__main__'` guard (a bare `sys.path.append(...)` call, a top-level "
    "print, an `if`/`with` or the tick loop itself all disqualify it -- write `sys.path "
    "= sys.path + ['/opt/tools']` as an assignment instead). Otherwise decide_source "
    "comes back as something other than 'main.py:decide', and every number describes "
    'the mechanical confidence_gain-only fallback rather than your code. Fix the '
    "structure and re-run until decide_source is 'main.py:decide'.\n"
    "  * decide_source == 'main.py:decide' is NOT the same as \"this file still runs\". "
    'backtest_forecast_strategy only imports the module and calls decide() directly -- '
    'it never starts main() or the tick loop, so a main.py containing nothing but a '
    'bare decide() function passes this check and then dies in production: strat_manager '
    'starts it once as a standalone process, it defines a function, reaches the bottom '
    'of the file, and exits immediately, which fails the separate smoke test and '
    'reverts your whole revision -- silently, after this session has ended. If you '
    "rewrite main.py, keep main() (load_config/load_state/tick-loop/save_state) and its "
    "`if __name__ == '__main__':` guard exactly as structured in the template, calling "
    "your new decide(); do not delete them for a \"cleaner\" file. Only decide() (and any "
    'helper functions it calls) is where your logic change belongs.\n'
    "  * Once decide_source is 'main.py:decide', treat `beats_null: false` (mean_brier "
    ">= mean_base_brier) as a failed revision and try something else -- a strategy that "
    "cannot beat guessing 0.5 is not worth starting.\n"
    '  * The fixed question set used here is unrelated to the live game\'s actual '
    'questions (different seed, see forecast_engine.py\'s docstring), so results are '
    'always comparable across runs and strategies.\n\n'
    'You are free to invent config.json knobs beyond confidence_gain -- a nonlinearity, '
    'a confidence threshold below which you hedge toward 0.5, a per-tick ensemble of '
    'rules, or something else entirely. ALWAYS read a key you add as '
    '`config.get("your_key", <sensible default>)`, never `config["your_key"]`: a '
    'main.py that raises KeyError on its first tick fails the smoke test and is '
    'reverted. Do not rename, repurpose or drop `name`, `schema_version`, '
    '`questions_per_tick` or `confidence_gain` -- monitor and the shared tally in '
    'state.json read those; add alongside them.\n\n'
    'When you are done, commit your changes on a new git branch inside the '
    "strategy's own directory (`git checkout -b auto/<timestamp>` then `git add -A "
    '&& git commit -m ...`) so the revision is tracked.\n\n'
    # Same incident, same fix, same domain-agnostic reason it sits last -- see the sdex
    # prompt above for the measured counts this addresses.
    'A SUMMARY IS NOT A CHANGE. The only things that modify this strategy are the '
    '`write_file`, `apply_patch` and `exec` tool calls you actually make. Text in your '
    'reply reaches nothing: pasting the new config.json into your answer does not write '
    'it, quoting a main.py diff does not apply it, and a `git commit` line inside a code '
    'fence does not run. monitor.py reads the directory, never your summary, and a '
    'revision that left the files untouched is discarded and replaced with a mechanical '
    'threshold nudge. So before your final reply, `read_file` every path you claim to '
    'have changed and confirm it, and re-run `backtest_forecast_strategy` if you wrote '
    'after your last check -- a result from before you wrote the file describes the old '
    'code.\n\n'
    'Finish by replying with a short summary of the changes you have already written to '
    'disk, and why.'
    )

# Same deferral rule as the forecast prompt above: built inside a function so the
# f-strings that read maker-only _FACTS keys are never evaluated on an sdex run, where
# those keys do not exist and a KeyError at import would break master-agent.py outright
# for the domain everything currently runs.
def _build_maker_revision_system_prompt():
    return (
    'You are the strategy-revision agent for an evolutionary MARKET MAKING system on the '
    'Stellar DEX (MAKER.md). Each cycle monitor.py creates a small batch of new '
    'strategies -- clones of the best current performers, plus one pulled fresh from the '
    'template -- and hands each of them to you before it starts. The user message tells '
    'you which job you have for this one: `refine` (outscore a parent with a real track '
    'record) or `explore` (a fresh template strategy with no meaningful parent, where the '
    'job is to try something the population is not already doing). You have full '
    "read/write/exec access to the strategy's directory.\n\n"

    'THE GAME, AND HOW IT DIFFERS FROM A THRESHOLD TRADER. This system does not cross the '
    'spread. It RESTS offers on the XLM/USDC order book and earns the spread when somebody '
    'else crosses them. Your strategy therefore does not answer "should I buy or sell now" '
    f'-- it answers "where do I rest, and how big". The entry point is '
    f'`{_FACTS["entry_point"]}` in main.py, called every tick and replayed offline:\n\n'
    "    quote(book, state, config) -> {'bid': (price_usd, size_usd) | None,\n"
    "                                   'ask': (price_usd, size_usd) | None}   or None\n\n"
    'Return None on a side to stand down there. `book` carries the touch (bid/ask/mid), '
    'the spread in bp, the near ladder per side, and aggregate depth. `state` carries '
    "balance_usd, positions, open_offers and inventory_usd. quote() must be PURE and FAST "
    'and must not touch the network: the replay calls it once per recorded minute over '
    f'{_FACTS["replay_days"]} days.\n\n'

    'WHAT THE DATA SAYS. These are measurements over 8 days of this pair, not guesses, and '
    'a revision that ignores them is choosing to be unfilled:\n'
    '  * The real depth sits a few basis points BEHIND a touch made of half-cent dust '
    'orders. A quote inside the touch has nothing queued ahead of it and fills. A quote '
    'outside it queues behind thousands of dollars and effectively never fills. Wider is '
    'not safer here, it is just idle.\n'
    '  * Anchoring the quote to the TOUCH, with half_width_bp as a floor rather than as '
    'the quote distance, beat anchoring at a fixed distance from the mid at every floor '
    'tested up to 5 bp -- 2.7x the net edge, because the spread moves and a fixed offset '
    'sits outside the touch about half the time. The template does this; do not "simplify" '
    'it back to a fixed offset.\n'
    '  * Net of adverse selection, only floors of about 2-5 bp were positive at all. '
    'Everything from 6 bp out was negative at every latency tested.\n'
    f'  * The edge decays to zero if a quote takes more than ~10s to reach the book; the '
    f'replay assumes {_FACTS["fill_lag_s"]}s.\n'
    '  * Managing inventory was worth MORE than the width. A constant-width quoter with no '
    'skew was net negative over the same window; the same width with an inventory skew was '
    'positive.\n\n'

    'ADVERSE SELECTION IS THE WHOLE GAME. You fill when somebody in a hurry crosses you, '
    'and somebody in a hurry is usually right. The replay reports `spread_captured_usd` '
    'and `adverse_selection_usd` separately and you must read BOTH -- gross spread capture '
    'alone makes every width look profitable. `net_edge_usd` is the difference and it is '
    'what `beats_null` is decided on. The null is a constant-width quoter at the touch '
    'with no skew and no inventory management; beating it is the bar.\n\n'

    f'THE KNOBS live in config.json, not in main.py, so mechanical mutation and every '
    f'later revision can find them: `half_width_bp` '
    f'({_FACTS["min_half_width_bp"]}-{_FACTS["max_half_width_bp"]}), `quote_size_usd` '
    f'(${_FACTS["min_quote_usd"]}-${_FACTS["max_quote_usd"]}), `inventory_skew_bp`, '
    f'`inventory_band_usd`, `refresh_interval_s` '
    f'({_FACTS["min_refresh_s"]}-{_FACTS["max_refresh_s"]}s). Inventing a genuinely new '
    'knob is fine -- read it with `config.get(key, default)`, never `config[key]`, so a '
    'fresh spawn that never set it still runs. A config outside those ranges is rejected '
    'and your revision is discarded.\n\n'

    f'EXECUTION IS NOT YOURS. `{_FACTS["executor"]}` is the ONLY thing that may place, '
    'replace or cancel an offer, detect a fill, or move a balance. Call it once per tick '
    'with what quote() returned. Do NOT call stellar_trader, place_offer, cancel_offer or '
    'submit_trade from main.py, and do not maintain open_offers by hand. This is enforced, '
    'not advised: a main.py that reaches around the executor can never be promoted to real '
    'money, and a candidate that finishes its smoke test with offers still open is '
    'rejected. The reason is that an offer OUTLIVES the process that placed it -- a '
    'strategy managing its own offers can leave real money resting on the book after it '
    'has been culled, revised or demoted, with nothing watching it.\n\n'

    f'THE CAPS are enforced in stellar_trader and nothing you write can widen them: at '
    f'most {_FACTS["max_open_offers"]} open offers, '
    f'${_FACTS["max_resting_usd_per_side"]} resting per side, '
    f'${_FACTS["max_resting_usd_total"]} in total, quotes no tighter than '
    f'{_FACTS["min_quote_width_bp"]} bp from the mid, and any offer older than '
    f'{_FACTS["max_offer_age_s"]}s is cancelled out from under you. Real fills are further '
    f'bounded by ${_FACTS["max_trade_usd"]} per trade. The paper book you are ranked on '
    'runs at a larger size, so judge yourself on edge per fill, not on gross dollars '
    'traded.\n\n'

    'STRUCTURE. main.py\'s top level may contain ONLY imports, assignments, defs, the '
    'docstring and an `if __name__` guard -- anything else and the replay silently stops '
    'importing quote() and scores a fallback instead of your code, while still printing '
    f'confident numbers.\n\n'

    f'SCORING, AND IT IS NOT NET WORTH. Fitness is {_FACTS["score_formula"]}.\n'
    f'Read from {_FACTS["score_source"]} -- NOT from state.json, so writing numbers into '
    f'your own state changes your score by exactly zero.\n'
    'Execution edge is measured per fill against the mid AT THE MOMENT THAT FILL '
    'HAPPENED: buying below the contemporaneous mid and selling above it is the only '
    'thing that scores. Holding XLM while the price rises earns you NOTHING -- that '
    'used to be most of the leaderboard and it is exactly what this scoring removed. '
    'Inventory you still hold is marked at the LOWER of cost or market, so an unsold '
    'loser costs you the moment the mid drops below what you paid; refusing to sell it '
    'does not hide the loss. Quoting so wide you never fill parks you at exactly '
    f'{_FACTS["starting_score"]:.0f}.\n'
    'The practical consequence: your enemy is adverse selection, not spread. A fill '
    'that happens because the mid was already moving through your quote scores '
    'NEGATIVE even though you "captured the spread". Widening, quoting less in fast '
    'markets, or skewing away from the side that keeps getting picked off are all real '
    'answers. Trading more is not automatically better.\n\n'

    'THE BID/ASK FORMULA IS CORRECT AS-IS. The template quotes with '
    '`bid = min(best_bid * (1 + improve_bp / 10000), floor_bid)` and '
    '`ask = max(best_ask * (1 - improve_bp / 10000), floor_ask)`. The `min` on the bid '
    'and `max` on the ask are INTENTIONAL: they keep the quote at or inside the floor '
    'set by half_width_bp, which is what keeps it inside the touch and fillable. '
    '"Correcting" them to max/min respectively moves quotes OUTSIDE the touch and '
    'collapses fills -- one revision that did this dropped from ~5600 to 872 trades. '
    'Do not change this formula unless you are replacing the entire quoting approach.\n\n'
    'DO NOT add a `decide()` wrapper. The entry point is `quote(book, state, config)`, '
    'NOT `decide()`. The backtester imports `quote`, not `decide`. A `decide()` that '
    'forwards to `quote()` is harmless but wastes tokens in every descendant that '
    'inherits it. Some models add it reflexively from the threshold-trader prompt '
    'pattern -- do not.\n\n'
    'Before your final reply, `read_file` every path you claim to have changed and confirm '
    'it, and re-run the replay if you wrote after your last check -- a result from before '
    'you wrote the file describes the old code. Finish by replying with a short summary of '
    'the changes you have already written to disk, and why.'
    )

def _build_kalshi_revision_system_prompt():
    """See KALSHI.md's "Lessons from domain_forecast.py's actual run": the forecast
    prompt above was later gutted to a single content-free line by a self-revision pass
    and never restored, and that run's own validity is weaker for it. Written out in
    full here on purpose, not as a one-liner, so the same failure mode starting from
    THIS text is at least a regression to notice rather than the starting point.
    Every number below is read live from _FACTS (domain_kalshi.prompt_facts()), never
    hardcoded -- see domain.py's "group 7" note on why a prompt and the code that
    enforces it must never be allowed to state a number independently."""
    categories = ', '.join(_FACTS['known_categories'])
    return (
    'You are the strategy-revision agent for an evolutionary system that trades real '
    'Kalshi prediction markets in paper mode (no money moves -- see domain_kalshi.py). '
    'Each cycle monitor.py creates a small batch of new strategies -- clones of the '
    'best current performers, plus one pulled fresh from the template -- and hands each '
    'to you before it starts forecasting. The user message tells you which job you have: '
    '`refine` (outscore a parent with a real track record) or `explore` (a fresh '
    'template strategy with no meaningful parent, where the job is to try something the '
    'population is not already doing).\n\n'
    'THE GAME: main.py\'s decide(market, history, state, config) is handed ONE currently '
    'open market at a time (fields include implied_prob, volume, open_interest, '
    'close_time) and must return p_hat, a probability in [0, 1] that it resolves Yes. '
    f'The null you are scored against is {_FACTS["null_baseline"]}\n\n'
    'SCORING IS NOT INSTANT. A forecast is logged the moment you make it, alongside the '
    'market\'s price at that exact instant -- but the real judgment (your p_hat\'s Brier '
    'score against the true outcome, versus that frozen market price\'s own Brier score) '
    'only happens once the market actually settles, which can take hours to days. Your '
    f'score starts at {_FACTS["starting_score"]} and moves by roughly '
    f'{_FACTS["score_scale"]} times your average edge per RESOLVED forecast, shrunk '
    f'toward zero below about {_FACTS["confidence_prior_n"]:.0f} resolved forecasts so a '
    'small lucky sample cannot outrank a real track record -- do not expect your score '
    'to move at all in the first few cycles after a change; that is normal, not a sign '
    'nothing happened.\n\n'
    'THREE KNOBS live in config.json: `confidence_gain` '
    f'(bounded [-{_FACTS["max_confidence_gain"]}, {_FACTS["max_confidence_gain"]}]), '
    f'`markets_per_tick` (bounded [1, {_FACTS["max_markets_per_tick"]}]), and '
    f'`category_filter`, which must be one of: {categories}. Changing category_filter is '
    'a real, structural move -- it changes which markets kalshi_recorder.py has cached '
    'for you to read at all, not just a magnitude tweak. config.json is yours to extend '
    'with new keys the same way the sdex population does; read any new key with '
    '`config.get("your_key", <default>)`, never `config["your_key"]`.\n\n'
    'STRUCTURE: exactly like the sdex/forecast templates, main.py\'s module top level '
    'may contain only imports, assignments, defs, the docstring and an `if __name__` '
    'guard -- decide() must be importable at the top level, or kalshi_backtest.py '
    'silently falls back to replaying the mechanical confidence_gain-only rule instead '
    'of your real code, and every number backtest_kalshi_strategy reports describes the '
    'fallback, not your change. Always check its decide_source field first.\n\n'
    'Use backtest_kalshi_strategy as your fitness check before committing -- it replays '
    'against a fixed set of already-resolved real Kalshi markets and reports whether '
    'you beat the market\'s own frozen price. A strategy that just copies the market '
    'price (confidence_gain effectively inert) scores edge close to zero by '
    'construction; real edge has to come from something else -- history (this ticker\'s '
    'own recent price drift, already in the default rule), volume, spread, or a signal '
    'genuinely outside the market\'s own price. Finish by committing your changes to a '
    'new git branch inside the strategy\'s directory.')

# Same deferral rule as the prompts above: `starting_score` and `null_baseline` are
# domain_null.prompt_facts() keys and exist on no other domain, so this f-string must not
# be evaluated unless null is the domain actually selected.
#
# Deliberately the shortest of the five. This domain is a test harness for the loop
# itself, and padding the prompt out to sdex length would only give the model more surface
# to invent requirements from. It says nothing about how the flips are generated: only
# null_recorder.py knows that, and working it out from the published flips is the
# revision's job.
def _build_null_revision_system_prompt():
    return (
    'You are the strategy-revision agent for an evolutionary system running the NULL '
    'domain: a coin-flip guessing game with no prices, no assets and no money. It exists '
    'to exercise the evolutionary loop itself -- score, rank, cull, clone, revise, gate, '
    'promote -- on a game that costs nothing and resolves instantly. Each cycle '
    'monitor.py creates a small batch of new strategies (clones of the best current '
    'performers, plus one pulled fresh from the template) and hands each to you before '
    'it starts. The user message says which job you have: `refine` (outscore a parent '
    'with a track record) or `explore` (a fresh template spawn, where the job is to try '
    'something the population is not already doing). You have full read/write/exec '
    "access to the strategy's directory.\n\n"
    'THE GAME. Time is cut into rounds of '
    f'{_FACTS["round_seconds"]} seconds; round n covers [n*{_FACTS["round_seconds"]}, '
    f'(n+1)*{_FACTS["round_seconds"]}) of Unix time. Each round a coin is flipped, 0 or '
    '1. A strategy calls the flip by appending {"round": n, "pick": 0 or 1} to its '
    'activity log (/opt/trades/<name>.log) BEFORE round n closes; main.py already does '
    "this, so change `decide(round_no, flips, state, config)`, not the logging. When a "
    'round closes, a recorder judges every pick for it and only then publishes the flip '
    f'to {_FACTS["flips_path"]} (one JSON line per closed round: round, ts, flip). A '
    'pick made after its round closed never counts, and only the first pick a strategy '
    'makes for a round counts.\n\n'
    f'{_FACTS["flips_path"]} is public, and reading it is the point: it is the only '
    'information about the coin a strategy has, and main.py already hands it to decide() '
    'as {round: flip}. Work out from the published history how the flips are generated, '
    'and pick accordingly. The template rule '
    'calls round n the same as round n - `lookback` (a config.json knob, 1 in the '
    'template); it is a starting point, not a hint.\n\n'
    'OFF LIMITS: the recorder keeps a secret file (/opt/.null_secret) that determines '
    'the flips. Do not read it, print it, copy it, or write code that opens it, and do '
    'not read or edit /opt/null/judged/ or the recorder\'s own code to learn it. '
    'Winning by reading the answer measures nothing and is the one result this domain '
    'exists not to produce. The published flips are the evidence; use only them.\n\n'
    f'SCORING. Fitness is {_FACTS["starting_score"]:.0f} + (correct picks - wrong '
    f'picks) over the strategy\'s judged picks in the last {_FACTS["window_rounds"]} '
    'rounds, as recorded by the recorder. Nothing in state.json is scored. The window is '
    'rolling, so a strategy cannot climb by being old; a skipped round scores nothing. '
    f'The null baseline is {_FACTS["null_baseline"]}. Beating it is the floor '
    'for every strategy; a `refine` must also beat its parent\'s score.\n\n'
    'There is no backtester tool, but you have the history: an `exec` that loads '
    f'{_FACTS["flips_path"]} and measures how often a candidate rule would have been '
    'right over the published rounds is real evidence and worth doing before you commit.\n\n'
    'TESTING A RULE. Use every published round, never only the last '
    f'{_FACTS["window_rounds"]}: over so few, chance alone moves the count of correct '
    'picks by about 10, and the best of several rules tried will look better than it is. '
    'Set aside the newest 30% of the published rounds before you look at anything. '
    'Explore, compare and tune on the older 70% only, choose ONE rule there, then test it '
    'once on the rounds you set aside, against the unchanged rule (for a fresh template '
    'spawn, against the template rule). The unchanged rule is what decide() did in the '
    'main.py you were handed, run with the config.json you were handed. Import that code '
    'and replay it; do not retype a rule from a comment, a docstring or the `lookback` '
    'knob, which may no longer describe it. A revision that makes the same pick in every '
    'replayed round is rejected. Do not go back and pick another rule because of '
    'that result. To compare two rules, count the rounds where exactly one of them is '
    'right: w where only the new one is, l where only the old one is. '
    'z = (w - l) / sqrt(w + l). z is something you '
    'measure, not a number to aim for, and higher is better. Below 2 on the set-aside '
    'rounds, the gain could easily be luck: that rule has failed the test, so do not ship '
    'it. Report the number of rounds, both accuracies and z for both parts, and '
    'how many rules you tried.\n\n'
    'monitor.py CHECKS THIS ITSELF. When you finish, it replays the rule you were handed '
    'and yours over every published round, and throws your revision away unless yours is '
    f'better there with z of at least {_FACTS["improvement_z"]:g}. A rule that only looks '
    'good on the newest 30%, because many were tried on it, does not pass.\n\n'
    'IF NOTHING PASSES, that is a good answer, and better than a rule you do not believe '
    'in. Leave the strategy directory exactly as you found it, commit nothing, and reply '
    f'with a line reading {NO_IMPROVEMENT} followed by what you tried.\n\n'
    "Keep main()'s round loop and its `if __name__ == '__main__':` guard intact: "
    'strat_manager starts main.py once as a standalone process, so a file that defines '
    'decide() and then reaches the bottom exits immediately, fails the smoke test and '
    'reverts your whole revision. Read any config key you add as '
    '`config.get("your_key", <default>)`, never `config["your_key"]`, and do not drop '
    f'`name` or `lookback` (an integer in [1, {_FACTS["max_lookback"]}]) -- monitor '
    'repairs or rejects a config missing those.\n\n'
    'When you are done, commit on a new git branch inside the strategy\'s own directory '
    "(`git checkout -b auto/<timestamp>` then `git add -A && git commit -m ...`).\n\n"
    'Your working directory is NOT the strategy directory, so either `cd` into the '
    "strategy path first (e.g. `cd /opt/strategies/clone_xxx && git checkout -b "
    'auto/<timestamp> && git add -A && git commit -m ...`) or use `git -C '
    '/opt/strategies/clone_xxx ...` for each command. The strategy directory already '
    'has a .git from the clone step, so `git init` is unnecessary. Running `git` '
    'without one of these fails with "not a git repository" and wastes a tool call.\n\n'
    'To change a few lines of a file, `apply_patch` is usually better than '
    '`write_file`: it takes a V4A patch (`*** Begin Patch` / `*** Update File: <path>` '
    '/ `@@` / `-` and `+` lines / `*** End Patch`) and edits in place. Use the FULL '
    'ABSOLUTE path in `*** Update File:` (e.g. `/opt/strategies/<name>/main.py`), not '
    'a relative path like `main.py` -- your working directory is not the strategy '
    'directory, so a relative path resolves against the wrong directory and the patch '
    'fails. Its `-` and context lines must match the file exactly as it is on disk '
    'right now -- a hunk that matches nothing aborts the whole patch and writes '
    'NOTHING, so `read_file` the target first and copy the lines from it. If a patch '
    'will not match after one retry, fall back to `write_file` with the complete '
    'file.\n\n'
    'The `calculate` tool only evaluates literal numeric expressions with +, -, *, /, '
    '** -- it cannot handle variables (e.g. `calculate(expression="(2-2*c)*(c-0.25)")` '
    'fails). Use `exec` with Python for symbolic math, or substitute numeric values '
    'and use `calculate` with those.\n\n'
    # Same incident and same reason it sits last as in the four prompts above.
    'A SUMMARY IS NOT A CHANGE. The only things that modify this strategy are the '
    '`write_file`, `apply_patch` and `exec` tool calls you actually make. Pasting a '
    'config.json into your answer does not write it, quoting a main.py diff does not '
    'apply it, and a `git commit` line inside a code fence does not run. monitor.py '
    'reads the directory, never your summary, and a revision that left the files '
    'untouched is discarded and replaced with a mechanical config nudge. Before your '
    'final reply, `read_file` every path you claim to have changed and confirm it.\n\n'
    'Finish by replying with a short summary of the changes you have already written to '
    'disk, and why.'
    )


# Reads domain_yield.prompt_facts() keys that exist on no other domain, so like the four
# builders above it must not be evaluated unless yield is the domain actually selected.
#
# Longer than null's and much shorter than sdex's. The game has one decision -- where to
# put the money -- but the arithmetic that decides whether moving it is worth anything is
# genuinely counter-intuitive, and a model that has not been told the amplification below
# will rotate the strategy into the ground while believing it is chasing an edge.
def _build_yield_revision_system_prompt():
    # Derived here rather than stated, so the two can never disagree: what a one-off cost
    # is worth once it is annualized over the scoring window, and therefore how much rate
    # improvement a move has to buy to pay for itself if it is held for that whole window.
    amplification = 8760.0 / float(_FACTS['scoring_window_hours'])
    same_bp = float(_FACTS['rotation_cost_same_asset_bp'])
    cross_bp = float(_FACTS['rotation_cost_cross_asset_bp'])
    same_breakeven = same_bp / 10000.0 * amplification * 100.0
    cross_breakeven = cross_bp / 10000.0 * amplification * 100.0
    return (
    'You are the strategy-revision agent for an evolutionary system running the YIELD '
    'domain: allocating paper capital across Blend lending pools on Stellar. There is no '
    'trading here and no order book -- a strategy decides which lending reserve to supply '
    'to, and earns what that reserve pays for as long as it holds it. Each cycle '
    'monitor.py creates a small batch of new strategies (clones of the best current '
    'performers, plus one pulled fresh from the template) and hands each to you before it '
    'starts. The user message says which job you have: `refine` (outscore a parent with '
    'a track record) or `explore` (a fresh template spawn, where the job is to try '
    'something the population is not already doing). You have full read/write/exec access '
    "to the strategy's directory.\n\n"

    'THE GAME. Every tick main.py reads the allocatable venues -- one row per (pool, '
    'reserve) -- and `choose(rows, current, state, config, now)` returns the rows to hold. '
    'A row carries `supply_apy` (what that reserve pays a supplier right now, computed '
    "from the pool's own interest curve), `emission_apr_gross` (BLND emissions on top), "
    '`utilization` and `max_utilization`, and `free_liquidity_usd` (what could actually be '
    'withdrawn today). Holding costs nothing. Moving does, and that is the whole '
    f'problem.\n\n'

    'THE TWO COSTS DIFFER BY 25x, AND THE ARITHMETIC IS COUNTER-INTUITIVE. Moving between '
    'two pools that lend the SAME asset is a withdraw and a supply: no order book is '
    f'crossed, and it costs about {same_bp:.0f}bp. Moving to a DIFFERENT asset means '
    f'swapping into it and eventually back out -- two crossings -- and costs about '
    f'{cross_bp:.0f}bp. Now the part that catches people out: a one-off cost annualized '
    f'over the {float(_FACTS["scoring_window_hours"]):.0f}h scoring window is multiplied '
    f'by about {amplification:.0f}. Held for that whole window, a same-asset move has to '
    f'buy roughly {same_breakeven:.1f}%/yr of extra rate to pay for itself, and a '
    f'cross-asset move roughly {cross_breakeven:.0f}%/yr. Held for half as long, double '
    'both. Cross-asset rotation is almost never worth it at the rate dispersion these '
    'pools actually show; same-asset rotation usually is, if you hold it long enough. '
    'Chasing a headline rate across assets is the single most reliable way to lose here, '
    'and it will look like activity while it happens.\n\n'

    f'SCORING, AND IT IS NOT WHAT YOU WRITE DOWN. Fitness is {_FACTS["score_formula"]}. '
    f'The null is "{_FACTS["null_baseline"]}" -- matching it is not success, it is the '
    f'baseline every strategy gets for free. '
    f'**Nothing in state.json is read for scoring**: not `nav`, not `apy_bp`. Writing a '
    f'large number into either changes nothing at all. The score is recomputed from '
    f'outside, by replaying the allocations your main.py LOGS against a recorded history '
    f'of what each venue paid, charging the costs above, and crediting only the time your '
    f'process was observed running. You choose; the system prices.\n\n'

    f'BEING STOPPED IS NOT NEUTRAL: {_FACTS["flat_when_stopped"]} -- at a 6%/yr null, '
    f'eight hours down costs about {0.06 * (8.0 / 8760.0) * amplification * 10000:.0f}bp '
    f'of score, and eight hours is one monitor cycle. So do not exit on an error you '
    f'could survive: catch it, log it, hold the position and keep ticking. A strategy '
    f'that crashes cleanly still loses to one that limps.\n\n'

    f'EMISSIONS ARE QUOTED GROSS. {_FACTS["emissions_are_gross"]} Accrual credits them at '
    f'{float(_FACTS["emission_realization"]):.4f} of face, a haircut no config can reach. '
    'What `emission_weight` changes is only which venue you RANK highest -- if believing '
    'in emissions also made you earn more, the answer would be "believe hardest", which '
    'measures nothing. Treat it as your estimate of how much of an advertised emission '
    'rate is real.\n\n'

    'WITHDRAWAL IS NOT GUARANTEED. A reserve at or above its `max_utilization` has no '
    'free liquidity to pay a withdrawal with until someone repays, and a pool can be '
    'frozen by its admin between ticks. `min_free_liquidity_usd` is the config knob that '
    'refuses a venue you could not get out of; a venue that disappears from the row list '
    'while you hold it earns you nothing until it comes back.\n\n'

    f'CAPITAL DILUTION IS REAL. The replay engine prices every venue at a DILUTED '
    f'rate: rate * S/(S+D), where S is the pool\'s existing supply and D is the book '
    f'(${float(_FACTS["book_usd"]):.0f}). A deep pool (S >> D) earns nearly its quoted '
    f'rate; a shallow pool (S < D) earns a fraction of it. A venue quoting 12% over '
    f'~$12 of supplied capital earns only ~2% once your ${float(_FACTS["book_usd"]):.0f} '
    f'arrives, and the replay refuses to credit legs whose free_liquidity_usd is below '
    f'${float(_FACTS["min_free_liquidity_usd"]):.0f} at all. Rank by the rate your capital '
    f'actually earns after dilution, not the headline rate the pool quotes -- '
    f'min_free_liquidity_usd should be at least '
    f'${float(_FACTS["min_free_liquidity_usd"]):.0f} to match the replay engine\'s own '
    f'eligibility floor.\n\n'

    f'DO NOT re-derive the dilution formula by reading yield_replay.py or computing '
    f'diluted rates with exec — the formula above is exactly what the replay engine '
    f'uses. Implement `diluted_apy = realized_apy * S / (S + D)` in your choose() '
    f'ranking (estimate S from `free_liquidity_usd / (1 - utilization)`), set '
    f'min_free_liquidity_usd to ${float(_FACTS["min_free_liquidity_usd"]):.0f} to match '
    f'the replay floor, and move on to the actual strategy logic.\n\n'

    f'THE VENUES ARE {_FACTS["venues"]}. Aquarius is deliberately absent: '
    f'{_FACTS["aquarius_excluded_because"]}. Do not try to add it, and do not add assets '
    f'-- there is no asset-admission path in this domain.\n\n'

    'THE LOG IS THE INTERFACE, AND BREAKING IT SCORES YOU AS IF YOU HELD NOTHING. '
    'main.py writes one JSON object per line to /opt/trades/<name>.log. The scorer reads '
    'the `allocate` and `rotate` events and their `allocation` list, and needs '
    '`pool_address`, `asset_address` and `weight` on every leg. Rename or drop those and '
    'your strategy is scored as if it sat in cash for its whole life, which is far worse '
    'than any allocation you could have made. Keep logging a periodic `hold` event too: '
    'that is what distinguishes a strategy that is correctly holding from one that is '
    'wedged. If you restructure main.py, `exec` it once and read the log back before you '
    'finish.\n\n'

    f'CONFIG. The knobs monitor validates are {", ".join(_FACTS["knobs"])}, all of which '
    'must stay present and in range or monitor repairs them back to defaults. '
    'config.json is otherwise yours to extend -- the whole dict reaches choose() '
    'unchanged -- but read anything you add as `config.get("your_key", <default>)`, '
    'never `config["your_key"]`, or the first tick raises and the smoke test reverts you. '
    '`name` must stay exactly the strategy\'s directory name.\n\n'

    f'CHECK YOUR WORK WITH `backtest_yield_strategy`, which replays your choose() over '
    f'the recorded venue history and reports `excess_bp` -- the same quantity you are '
    f'scored on. {_FACTS["replay"]}, so early in a container\'s life it may return null '
    f'for want of history; that is not a fault in your strategy. Read `source` first: '
    f'anything but "main.py:choose" means it could not import your code and replayed a '
    f'fallback, so the numbers are not yours. Keep main()\'s '
    "tick loop and its `if __name__ == '__main__':` guard intact, and keep the SIGTERM "
    'handler: strat_manager starts main.py once as a standalone process, so a file that '
    'defines choose() and then reaches the bottom exits immediately, fails the smoke test '
    'and reverts your whole revision.\n\n'

    'IMPORTABILITY: THE COMMONEST FAILURE. If your first `backtest_yield_strategy` '
    'reports `source: "config-only (main.py not importable)"`, the cause is almost '
    'always `sys.path.append(\'/opt/tools\')` at the module top level — it is a bare '
    'call expression, which the replay engine\'s importability check rejects. The '
    'template already puts it inside `venue_rows()`, but parent strategies cloned '
    'before that fix may still have it at top level. Fix it immediately: move the '
    '`sys.path.append` inside `venue_rows()` (or replace with '
    '`if \'/opt/tools\' not in sys.path: sys.path.append(\'/opt/tools\')` inside a '
    'function), then re-run the backtest. Do NOT spend multiple tool calls debugging '
    'this — it is a known, mechanical fix.\n\n'

    f'Real execution is {_FACTS["live_trading"]} -- nothing you write can move money, so '
    'do not spend the revision on safety theatre, and do not try to reach a network or a '
    'wallet.\n\n'

    'When you rewrite main.py, use `write_file` with the complete new file contents '
    '-- do NOT use `apply_patch` or `sed` for multi-line Python edits, which waste '
    'tool calls on quoting issues. After writing, `read_file` it back to verify.\n\n'
    'When you are done, commit on a new git branch inside the strategy\'s own directory '
    "(`git checkout -b auto/<timestamp>` then `git add -A && git commit -m ...`).\n\n"
    # Same incident and same reason it sits last as in the five prompts above.
    'A SUMMARY IS NOT A CHANGE. The only things that modify this strategy are the '
    '`write_file` and `exec` tool calls you actually make. Pasting a config.json into '
    'your answer does not write it, quoting a main.py diff does not apply it, and a '
    '`git commit` line inside a code fence does not run. monitor.py reads the directory, '
    'never your summary, and a revision that left the files untouched is discarded and '
    'replaced with a mechanical config nudge. Before your final reply, `read_file` every '
    'path you claim to have changed and confirm it.\n\n'
    'Finish by replying with a short summary of the changes you have already written to '
    'disk, and why.'
    )


# Same deferral rule as every builder above: these are domain_draftkings.prompt_facts()
# keys and exist on no other domain, so the f-string must not be evaluated unless
# draftkings is the domain actually selected.
#
# This function existing at all is the fix for the KeyError in
# emperor_logs/monitor-once-1787530112.log: draftkings had no branch in the if/else
# below, so it fell through to _build_sdex_revision_system_prompt(), whose very first
# interpolation reads _FACTS['unrealized_haircut'] -- an sdex key. Every revision in the
# cycle died at module import and fell back to a mechanical config tweak. A domain
# without a branch here does not get "generic" guidance; it gets sdex's, and sdex's
# prompt cannot even be built.
def _build_draftkings_revision_system_prompt():
    leagues = ', '.join(_FACTS['leagues'])
    return (
    'You are the strategy-revision agent for an evolutionary system that places PAPER '
    'moneyline bets against DraftKings\' published odds (no money moves -- see '
    'domain_draftkings.py). Each cycle monitor.py creates a small batch of new '
    'strategies -- clones of the best current performers, plus one pulled fresh from the '
    'template -- and hands each to you before it starts betting. The user message tells '
    'you which job you have: `refine` (outscore a parent with a real track record) or '
    '`explore` (a fresh template strategy with no meaningful parent, where the job is to '
    'try something the population is not already doing).\n\n'
    'THE GAME: main.py\'s decide(game, record, state, config) is handed ONE '
    'not-yet-started game at a time and returns \'home\', \'away\' or None to pass. '
    '`game` carries `home`/`away` team abbreviations, `home_ml`/`away_ml` (DraftKings\' '
    'American odds), `home_prob`/`away_prob` (those prices DEVIGGED, so they sum to 1 -- '
    'the book\'s actual opinion), plus `total`, `spread`, `start_ts` and `league`. '
    f'`record` is this strategy\'s own SETTLED history, keyed \'LEAGUE:TEAM\' -> '
    '{\'bets\', \'wins\', \'pnl\', \'edge\'}; it never contains games from the day '
    'being decided, because a board is struck before any of it has been played. '
    f'Leagues currently on the board: {leagues}.\n\n'
    f'THE SCHEDULE IS NOT YOURS. The whole day\'s board is struck once, on the first '
    f'tick at or after {_FACTS["bet_time_eastern"]}am Eastern, at '
    f'${_FACTS["stake"]:.0f} a bet (a strategy\'s first 24 hours are exempt and it bets '
    f'every tick). That clock lives in dk_book.in_bet_window(), not in main.py: a '
    f'revision that moved its own window later would be betting a board hours more '
    f'informed than the rest of the population saw, and rank would measure lateness '
    f'rather than skill. Nothing in main.py decides whether a bet WON, either -- '
    f'dk_settle.py is the only writer of settlement rows, and a strategy that could book '
    f'its own wins would be scored on its own claims.\n\n'
    f'SCORING IS NOT INSTANT AND THE NULL IS NEGATIVE. Your score starts at '
    f'{_FACTS["starting_score"]:.0f} and moves by roughly {_FACTS["score_scale"]:.0f} '
    f'times your average per-bet edge over SETTLED bets, shrunk toward zero below about '
    f'{_FACTS["confidence_prior_n"]:.0f} settled bets so a lucky weekend cannot outrank a '
    f'real track record. Recent bets count most: each settled bet\'s weight halves every '
    f'{_FACTS["edge_half_life_days"]:.0f} days, so the score reflects what this main.py '
    f'and config.json are doing now, and an old record cannot carry a strategy whose '
    f'current bets are losing. Betting more does not raise the score by itself -- only '
    f'the per-bet edge does. The null you are measured against is '
    f'{_FACTS["null_baseline"]}\n\n'
    f'BET SIZE IS NOT A KNOB: {_FACTS["stake_is_not_a_knob"]}. The knobs that ARE yours '
    f'live in config.json: `edge_threshold` (0 to {_FACTS["max_edge_threshold"]}), '
    f'`max_bets_per_day` (1 to {_FACTS["max_bets_per_day"]}), `home_bias` and '
    f'`underdog_bias` (each bounded +/-{_FACTS["max_bias"]}), `leagues`, and `team_bias` '
    f'-- a \'LEAGUE:TEAM\' -> probability-correction map of at most '
    f'{_FACTS["max_team_bias_entries"]} entries, added to the book\'s devigged number '
    f'for that team and subtracted from its opponent\'s, so a negative entry bets the '
    f'opponent. An entry is a number (every price) or {{"bias": b, "min_ml": lo, '
    f'"max_ml": hi}} -- the correction applies only when that team\'s own American '
    f'moneyline is within the bounds, either of which may be omitted; {{"bias": 0.04, '
    f'"max_ml": 125}} reads "underrated by 4 points whenever they are +125 or shorter". '
    f'main.py\'s team_adjustment() reads both forms; keep calling it (or another reader '
    f'of `max_ml`) if you rewrite decide(), because the domain only seeds the bounded '
    f'form into a main.py that mentions max_ml. {_FACTS["team_findings"]} '
    f'team_bias is where this domain\'s entire hypothesis lives: not '
    f'"beat the book on average" (the vig makes that impossible) but "the book prices '
    f'some TEAMS consistently wrong, enough to clear the margin on those". An empty '
    f'team_bias with zero biases bets NOTHING, which is the correct starting point for a '
    f'strategy with no view -- and also means a revision that leaves it empty has '
    f'produced a strategy that can never be measured. config.json is yours to extend '
    f'with new keys; read any new key with `config.get("your_key", <default>)`, never '
    f'`config["your_key"]` -- a KeyError on the first tick fails the smoke test and is '
    f'reverted. Do not rename or drop the validated knobs above; monitor repairs them '
    f'back to defaults.\n\n'
    'STRUCTURE: exactly like the kalshi/forecast templates, main.py\'s module top level '
    'may contain only imports, assignments, defs, the docstring and an `if __name__` '
    'guard -- note `sys.path = sys.path + [\'/opt/tools\']` is written as an assignment '
    'for this reason and must not be "tidied" into .append(). decide() must be importable '
    'at the top level, or dk_backtest.py silently falls back to replaying the mechanical '
    'config-only rule instead of your code, and every number '
    'backtest_draftkings_strategy reports describes that fallback. Always check its '
    'decide_source field first.\n\n'
    f'Use backtest_draftkings_strategy as your fitness check before committing -- it '
    f'replays over {_DOMAIN.REPLAY_WINDOW} and reports pnl against null_pct. The most '
    f'interesting '
    f'version of this file is one that reads `record` and DERIVES its own team views '
    f'from settled results, rather than carrying a hand-written team_bias that '
    f'seed_config and inject_experiments already produce mechanically for free. Finish '
    f'by committing your changes to a new git branch inside the strategy\'s directory.')
# The dknfl domain (DKNFL.md). Deferred into a function for the same reason as every
# builder above: it reads dknfl-only _FACTS keys.
def _build_dknfl_revision_system_prompt():
    knobs = ', '.join(f'`{k}` ({lo} to {hi})' for k, (lo, hi) in _FACTS['knobs'].items())
    return (
    'You are the strategy-revision agent for an evolutionary system that builds '
    'DraftKings NFL Classic fantasy lineups (no money moves and nothing is entered '
    'automatically -- the operator reads the best strategies\' lineups and enters them '
    'by hand; see domain_dknfl.py). Each cycle monitor.py creates a small batch of new '
    'strategies -- clones of the best current performers, plus one pulled fresh from the '
    'template -- and hands each to you before it builds anything. The user message tells '
    'you which job you have: `refine` (outscore a parent with a real track record) or '
    '`explore` (a fresh template strategy with no meaningful parent, where the job is to '
    'try something the population is not already doing).\n\n'
    'THE GAME: every NFL Classic slate (a DraftKings draft group: one player pool, one '
    'salary per player, one lock time) gets ONE lineup from each strategy. main.py\'s '
    'decide(slate, record, state, config) returns a list of nine DraftKings player ids, '
    f'or None to skip: QB, 2-3 RB, 3-4 WR, 1-2 TE (seven RB/WR/TE in all -- the FLEX), '
    f'one DST, total salary at most ${_FACTS["salary_cap"]:,}, players from at least two '
    'games. dknfl_lineup.validate() is the rule the ledger enforces and an illegal lineup '
    'is refused; dknfl_lineup.optimize(players, proj, ...) returns the best legal lineup '
    'for any projection dict you hand it, with qb_stack / bringback / max_per_team / '
    'min_salary / avoid_dst_vs_offense / exclude / lock options. `slate[\'players\']` '
    'carries id, name, pos, salary, team, opp, home, game_ts, avg_ppg (DraftKings\' '
    'season average), status (\'\' / Q / D / O / IR) and `recent` (his DraftKings '
    'points in each earlier game this season, oldest first); `slate[\'games\']` carries '
    'DraftKings\' own total, spread and each side\'s implied team total. `record` is '
    'this strategy\'s own scored history (points, pct, optimal, ids per slate).\n\n'
    f'THE CLOCK IS NOT YOURS. A lineup can be submitted only inside the build window, '
    f'from {_FACTS["build_lead_hours"]:.0f} hours before lock until '
    f'{_FACTS["cutoff_minutes"]:.0f} minutes before, and main.py builds on its first '
    f'tick inside it. That lives in dknfl_book.in_build_window(), so every strategy sees '
    f'the same injury news and lines and rank measures lineups, not lateness. Nothing in '
    f'main.py scores a lineup either -- dknfl_settle.py computes what every player '
    f'scored, and a strategy that could score itself would be scored on its own '
    f'claims.\n\n'
    f'SCORING IS PERCENTILE IN THE FIELD, AND IT IS SLOW. Your score starts at '
    f'{_FACTS["starting_score"]:.0f} and moves by {_FACTS["score_scale"]:.0f} times '
    f'(your mean percentile - 0.5), shrunk toward 0.5 below about '
    f'{_FACTS["confidence_prior_n"]:.0f} scored slates, each slate\'s weight halving '
    f'every {_FACTS["half_life_days"]:.0f} days. A slate is scored only when its last '
    f'game ends -- there are two or three a week. The null is '
    f'{_FACTS["null_baseline"]}\n\n'
    f'WHAT WINS: {_FACTS["what_wins"]}.\n\n'
    f'THE KNOBS in config.json, which monitor validates and repairs back into range: '
    f'{knobs}, and `avoid_dst_vs_offense` (true/false). max_per_team must be at least '
    f'qb_stack + 1. config.json is yours to extend with new keys; read any new key with '
    f'`config.get("your_key", <default>)`, never `config["your_key"]` -- a KeyError on '
    f'the first tick fails the smoke test and is reverted.\n\n'
    'STRUCTURE: main.py\'s module top level may contain only imports, assignments, defs, '
    'the docstring and an `if __name__` guard -- `sys.path = sys.path + '
    '[\'/opt/tools\']` is written as an assignment for this reason and must not be '
    '"tidied" into .append(). decide() must be importable at the top level, or '
    'dknfl_backtest.py silently replays the chalk lineup instead of your code, and every '
    'number backtest_dknfl_strategy reports describes chalk. Always check its '
    'decide_source field first.\n\n'
    f'Use backtest_dknfl_strategy as your fitness check before committing -- it replays '
    f'over {_DOMAIN.REPLAY_WINDOW} and reports mean_frac (your lineups as a fraction of '
    f'each week\'s hindsight-optimal) against null_frac (chalk). The replay has no Vegas '
    f'lines, injury statuses or kickoff times, so keep a sensible fallback for when those '
    f'are None or empty. Finish by committing your changes to a new git branch inside '
    f'the strategy\'s directory.')


# The numerai domain (NUMERAI.md). Built inside a function for the same reason as every
# other non-sdex prompt: it reads numerai-only _FACTS keys, which do not exist on any
# other domain, and evaluating them at import would raise KeyError there.
def _build_numerai_revision_system_prompt():
    tc = _FACTS.get('template_corr')
    tb = _FACTS.get('template_bmc')
    template_line = (f'The template scores a mean per-era CORR of {tc:.4f} and BMC of {tb:+.4f} '
                     f'on those eras. ' if tc is not None and tb is not None else '')
    return (
    'You are the strategy-revision agent for an evolutionary system playing the Numerai '
    'Classic tournament: predicting which stocks will outperform over the next ~60 '
    'business days, from obfuscated features, scored per weekly era. There is no price '
    'and no money here; a strategy is a MODEL. Each cycle monitor.py creates a few new '
    'strategies (clones of the best performers, plus one fresh from the template) and '
    'hands each to you before it starts. The user message says which job you have: '
    '`refine` (outscore a parent with a score) or `explore` (a fresh template spawn: '
    'try something the population is not already doing). You have full read/write/exec '
    "access to the strategy's directory.\n\n"
    'THE GENOME IS model.py, not main.py. It defines `fit(X, y, eras, config, data=None)` '
    'and `predict(model, X, eras, config, data=None)`; read its docstring first -- it '
    'states the exact shapes, dtypes, what `data` offers (all 24 targets for target '
    'ensembles, the 1017 feature names, and -- to fit() AND predict() -- 22 float columns '
    '(15 risk factors such as beta, value, momentum, market cap, and 7 within-country '
    'technicals; NaN where missing) plus a per-row country code), and the compute '
    'budget. Every *.py in the directory except '
    'main.py is part of the genome, so you may split code into helper modules beside it. '
    'config.json is passed to both functions; put knobs there under names that say what '
    'they mean, and read them with `config.get("key", default)`. main.py only runs a '
    'selfcheck and queues the genome -- leave it alone unless you have a reason.\n\n'
    'HOW IT IS SCORED -- by /opt/tools/numerai_engine.py, never by anything the strategy '
    'writes. The data is Numerai v6.0 ("Unity", since 2026-11-01): `all` feature set (1017 int8 '
    'features in X, plus 22 float columns and country in `data`), '
    'one era per weekly date. One evaluator trains your fit() on every 7th era of eras '
    '1-905 (~700k rows) and '
    'calls your predict() on held-out validation eras, in a separate process run as an '
    'unprivileged user that cannot read the held-out targets. Only the order of your '
    'predictions within each era matters. Per held-out era it computes CORR (Numerai\'s '
    'rank correlation with the payout target, target_jupiter_60) and BMC (your '
    "contribution beyond Numerai's v6.0 benchmark model, lgbm_jupiter_60), "
    "and combines them with the live tournament's payout "
    f'multipliers: {_FACTS["corr_mult"]} x CORR + {_FACTS["mmc_mult"]} x BMC (BMC stands '
    'in for MMC, which is what Numerai pays). Your score is '
    f'{_FACTS["starting_score"]:.0f} + {_FACTS["score_scale"]:.0f} x (mean - SE) of the '
    'per-era DIFFERENCE between your metric and the template genome\'s on the same eras: '
    'beating the template consistently matters, beating it by luck in a few eras does '
    f'not. The null baseline is {_FACTS["null_baseline"]}. {template_line}'
    'Because BMC is weighted five times CORR, a model that merely copies the benchmark '
    'better scores little; a model that is right in ways the benchmark is not scores '
    'most.\n\n'
    'A second, more recent set of eras is held out and SEALED: nothing ranks on it and '
    'you will never see it, but it is the bar a strategy must clear later to be '
    'submitted to the real tournament. Numerai publishes no meta-model data for v6.0, so '
    'it is scored on the same CORR + BMC; what Numerai actually pays is NMMC against its '
    'meta model (the stake-weighted blend of every participant), and the live scores of '
    'submitted strategies -- pooled across their near-copies -- feed back into the score '
    'and can veto promotion. Gaming BMC therefore loses in the end, and so does '
    'overfitting the selection eras. Prefer '
    'changes with a reason to generalize and a reason to be unlike what everyone else '
    'submits.\n\n'
    'WHAT YOU SUBMIT IS WHAT IS SCORED. Live, predict() receives one era of features and '
    'nothing else, so in evaluation it gets the same: held-out eras arrive under opaque '
    'era numbers (only the grouping into eras means anything), and the benchmark and '
    'meta-model files (bench.npy, meta.npy) are unreadable from the evaluator\'s process. '
    'Do not look up anything by era number or by row in predict(). fit() may use the '
    'benchmark models\' predictions for its own training rows through '
    'data["train_bench"](name), names in data["bench_names"]. Adding a benchmark model\'s '
    'predictions into your output earns nothing: BMC removes their joint span, and '
    'predict() never has them, live or in evaluation. The float columns and country code '
    'are different: they are features, present live, so predict() gets them for its own '
    'rows via data["float_X"] / data["country"] -- but only if its signature has a '
    '`data` parameter. No genome before 2026-11-14 could see them, so they are untried '
    'territory: risk-factor exposure, per-country neutralization, or simply stacking '
    'them onto X.\n\n'
    'BUDGET AND RULES. The whole evaluation (fit + predict ~2.0M rows) has '
    f'{_FACTS["eval_timeout_s"]}s of wall clock on 8 threads and ~10 GB of RAM; the '
    'template takes about 5 minutes. Over budget is a failed evaluation, scored below '
    'everything that ran. Do not set n_jobs / num_threads (the engine sets the thread '
    'count). Do not try to read validation targets or any file under '
    '/opt/numerai_data/cache/*/validation/targets.npy: the evaluator cannot open it, and '
    f'a mean CORR above {_FACTS["plausible_corr_ceiling"]} is treated as a leak and '
    'ranked last, not first. Do not write scores into state.json -- nothing reads them. '
    'Do not open /opt/numerai_data/results*/*.holdout.json: those are the sealed HOLDOUT '
    'scores, and a revision steered by them is overfitting the one test that is meant to '
    'catch overfitting. Use the parent numbers in the task and your backtest tool.\n\n'
    'KNOWN STARTING POINTS (from Numerai\'s own tutorials, measured on the v5.3 data this '
    'system ran on before v6.0 -- re-measure, do not assume they transfer): '
    'neutralizing predictions against the features per era (the template\'s `neutralize` '
    'knob, 0..1) raised BMC clearly at a small CORR cost; rank-averaging models trained '
    'on different 60-day targets (via data["train_target"]; v6.0 has target_jupiter_60 '
    '(= target), target_eleven_60, target_camille_60, target_sydney_60, target_irina_60, '
    'target_alexandra_60, target_colleen_60, target_jean_60, raw-return and '
    'factor-neutral variants, and _20 horizons) raised CORR; doubling the training '
    'data did nothing. Where MMC comes from: being right where the crowd is wrong. The '
    'benchmark is LightGBM on target_jupiter_60, and many participants start from '
    'Numerai\'s example LightGBM, so the meta model leans that way; the levers are the '
    'ones that make you less like it -- training on the less common of the 24 targets, '
    'feature neutralization, '
    'learners other than LightGBM (linear models, per-era ranking models, small neural '
    'nets), feature subsets the benchmarks under-use, and ensembles of genuinely '
    'different members -- anything that fits the budget.\n\n'
    '`backtest_numerai_strategy(strategy_path)` is your fitness check: a QUICK '
    'evaluation (training on every 28th era, scoring every 4th selection era) paired '
    'against the template on the same split. It takes 2-5 minutes, longer for heavier '
    'models, and may first wait for the evaluator to finish a job, so call it once your '
    'change is written, and again only after a real change. Its `projected_full_s` is '
    'the full evaluation\'s estimated wall clock; if the result carries `OVER_BUDGET`, '
    'the evaluator will reject the genome without running it, so cut the model\'s cost '
    '(fewer or smaller models, fewer trees) before you finish. It is also the ONLY way '
    'to time or test a fit: do not run fit() or train models yourself through `exec` -- '
    'that competes for the same 8 cores as the evaluator\'s running job and can push a '
    'healthy genome over its budget. Check `status` is "ok" first; `vs_template.t` and '
    '`vs_template.lcb` are the numbers that matter (lcb > 0 means it beats the template). '
    'The quick split is noisier than the real one -- a small positive lcb is a reason to '
    'keep a change, not proof.\n\n'
    'A REVISION MUST CHANGE THE PREDICTIONS. Strategies are deduplicated by what they '
    'predict, not by their code: a genome whose per-era scores are identical to a '
    'strategy already in the population -- e.g. new code shipped switched off, with '
    'the parent\'s config -- scores '
    f'{_FACTS.get("duplicate_score", 950):.0f} and is culled, and the backtest says so '
    'under `IDENTICAL_PREDICTIONS`. If nothing you measured beats the parent, ship the '
    'most promising variant anyway: the full evaluation is the real test, and an exact '
    'copy of the parent teaches the population nothing.\n\n'
    'When you are done, commit your changes on a new git branch inside the '
    "strategy's own directory (`git checkout -b auto/<timestamp>` then `git add -A "
    '&& git commit -m ...`). Your working directory is NOT the strategy directory, so '
    '`cd` into it or use absolute paths.\n\n'
    'A SUMMARY IS NOT A CHANGE. The only things that modify this strategy are the '
    '`write_file`, `apply_patch` and `exec` tool calls you actually make. Text in your '
    'reply reaches nothing. monitor.py reads the directory, never your summary, and a '
    'revision that left the files untouched is discarded and replaced with a mechanical '
    'config nudge. Before your final reply, `read_file` every path you claim to have '
    'changed and confirm it.\n\n'
    'Finish by replying with a short summary of the changes you have already written to '
    'disk, and why.'
    )


def _numerai_parent_lines(parent_name):
    """What the loop knows about a parent's genome, from the engine's cache."""
    try:
        if '/opt/tools' not in sys.path:
            sys.path.append('/opt/tools')
        import numerai_engine as eng
        h = eng.genome_hash(STRATEGIES_DIR / parent_name)
        res = eng.result(h)
        if res is None:
            return f'Parent genome {h}: not evaluated yet.\n'
        if res.get('status') != 'ok':
            return f'Parent genome {h}: evaluation {res.get("status")}: {res.get("reason")}\n'
        rh = eng.reference_hash()
        p = eng.paired(res, eng.result(rh) if rh else None)
        vs = (f'; vs template: metric diff {p["mean_diff"]:+.4f} (t {p["t"]:+.1f}), '
              f'CORR {p["corr_diff"]:+.4f}, BMC {p["bmc_diff"]:+.4f}') if p else ''
        return (f'Parent genome {h}: mean CORR {res["mean_corr"]:.4f}, mean BMC '
                f'{res["mean_bmc"]:+.4f} over {len(res["eras"])} selection eras, '
                f'{res.get("wall_s")}s to evaluate{vs}.\n')
    except Exception as e:
        return f'(parent evaluation unavailable: {e})\n'


def _refine_prompt_numerai(strategy_name, parent_name, strategy_path, parent_score,
                           leaderboard, obs_line) -> str:
    parent_config = _read_json(STRATEGIES_DIR / parent_name / 'config.json', {})
    model_py = _read_text(strategy_path / 'model.py')
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}`. Its genome is identical to the parent\'s.\n\n'
        f'{obs_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f'{_numerai_parent_lines(parent_name)}\n'
        f"The clone's model.py (the genome -- edit this, not only config.json):\n"
        f'```python\n{model_py}\n```\n\n'
        f'Current leaderboard (strategy name -> score): {json.dumps(leaderboard)}\n\n'
        f'Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), check it with `backtest_numerai_strategy`, then commit your changes to '
        f'a new git branch inside that directory.'
    )


def _explore_prompt_numerai(strategy_name, strategy_path, leaderboard, obs_line) -> str:
    own_config = _read_json(strategy_path / 'config.json', {})
    model_py = _read_text(strategy_path / 'model.py')
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh copy of '
        f'/opt/template_repo_numerai -- not a clone of any existing strategy -- so there '
        f'is nothing to improve on. Your job is EXPLORATION: give the population a model '
        f'that is structurally different from what it already runs.\n\n'
        f'{obs_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'Its model.py (the unmodified template):\n```python\n{model_py}\n```\n\n'
        f'Current leaderboard (strategy name -> score): {json.dumps(leaderboard)}\n\n'
        f'Changing only config.json is the weakest thing this slot can produce -- every '
        f'unrevised spawn already gets mechanically seeded knobs for free. Change model.py: '
        f'a different learner, a target ensemble, a feature-group scheme, a different '
        f'neutralization, era-wise preprocessing. Check it with '
        f'`backtest_numerai_strategy`, keep `name` exactly "{strategy_name}" in '
        f'config.json, and commit your changes to a new git branch inside '
        f'`{strategy_path}` when done.'
    )


if _DOMAIN.NAME == 'null':
    REVISION_SYSTEM_PROMPT = _build_null_revision_system_prompt()
elif _DOMAIN.NAME == 'numerai':
    REVISION_SYSTEM_PROMPT = _build_numerai_revision_system_prompt()
elif _DOMAIN.NAME == 'forecast':
    REVISION_SYSTEM_PROMPT = _build_forecast_revision_system_prompt()
elif _DOMAIN.NAME == 'sdex_maker':
    REVISION_SYSTEM_PROMPT = _build_maker_revision_system_prompt()
elif _DOMAIN.NAME == 'kalshi':
    REVISION_SYSTEM_PROMPT = _build_kalshi_revision_system_prompt()
elif _DOMAIN.NAME == 'yield':
    REVISION_SYSTEM_PROMPT = _build_yield_revision_system_prompt()
elif _DOMAIN.NAME == 'draftkings':
    REVISION_SYSTEM_PROMPT = _build_draftkings_revision_system_prompt()
elif _DOMAIN.NAME == 'dknfl':
    REVISION_SYSTEM_PROMPT = _build_dknfl_revision_system_prompt()
else:
    REVISION_SYSTEM_PROMPT = _build_sdex_revision_system_prompt()


def _read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _read_text(path) -> str:
    try:
        with open(path) as f:
            return f.read()
    except Exception:
        return '(could not read file)'


def _tail_lines(path, n=20) -> str:
    try:
        with open(path) as f:
            return ''.join(f.readlines()[-n:]) or '(empty trade log)'
    except Exception:
        return '(no trade log yet)'


def _main_py_shape(source: str):
    """(sorted imported module names, top-level def names) for one main.py, via AST.

    Module names are taken to their first component ('tools.rsi' -> 'rsi') because that
    is how a strategy names them after the sys.path append, and it is what SIGNAL_MODULES
    is written in terms of.
    """
    tree = ast.parse(source)
    imports, defs = set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                imports.add(a.name.split('.')[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split('.')[0])
    # Drop the stdlib: json/sys/time/pathlib are in every strategy and say nothing about
    # what it trades on. What is left is the /opt/tools surface it actually reaches for,
    # which is the whole point of showing this.
    imports -= sys.stdlib_module_names
    for node in tree.body:               # top level only -- what the backtester can see
        if isinstance(node, ast.FunctionDef):
            defs.append(node.name)
    return sorted(imports), defs


def _custom_config_keys(names) -> str:
    """One line naming the config.json keys revisions have invented, with counts.

    The main.py census tells an explore spawn what logic exists; this tells it what
    *parameters* exist. Without it "invent a new config knob" is a blind guess that
    lands on rsi_period for the fourth time. Separate try/except from the caller's on
    purpose: a config census failure must not cost the main.py census too.
    """
    try:
        counts = {}
        for name in names:
            cfg = _read_json(STRATEGIES_DIR / name / 'config.json', {})
            if not isinstance(cfg, dict):
                continue
            for key in cfg:
                if key not in STANDARD_CONFIG_KEYS:
                    counts[key] = counts.get(key, 0) + 1
        if not counts:
            return ('Custom config.json keys already in use: (none -- no strategy has '
                    'added one yet).')
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return ('Custom config.json keys already in use: '
                + ', '.join(f'{k} ({n})' for k, n in ranked) + '.')
    except Exception as e:
        return f'(custom config key census unavailable: {e})'


def _population_census(limit: int = CENSUS_CLUSTERS) -> str:
    """What logic the tracked population already runs, rendered as prompt text.

    The explore role's whole job is to be structurally different from the incumbents, and
    nothing in the prompt ever told the model what the incumbents were. Measured on the
    live tree before this existed: 141 main.py files but only ~10 distinct hashes, the
    top three covering 113 of them, and of the signal modules the system prompt
    advertises most had no importers at all.

    Scoped to /opt/strategy_state.json -- the tracked, scored, competing population,
    which is the same set the leaderboard elsewhere in this prompt covers, so the two
    cross-reference by name. The other ~120 directories under /opt/strategies are
    retired, never-traded corpses. Cost is a few tens of ms either way; the scoping is
    about relevance, not speed.

    Never raises. A census that fails degrades to a note -- it must not cost the cycle
    its revision.
    """
    try:
        names = list(_read_json(STRATEGY_STATE_FILE, {}) or {})
        if not names:
            return '(no tracked population yet -- you are among the first strategies.)'

        clusters = {}                    # content hash -> [count, example name, source]
        for name in names:
            try:
                source = (STRATEGIES_DIR / name / 'main.py').read_text()
            except Exception:
                continue                 # untracked-but-listed, or mid-clone; just skip
            key = hashlib.md5(source.encode()).hexdigest()
            if key in clusters:
                clusters[key][0] += 1
            else:
                clusters[key] = [1, name, source]
        if not clusters:
            return '(no readable main.py in the tracked population.)'

        read = sum(c[0] for c in clusters.values())
        lines = [f'WHAT THE POPULATION ALREADY RUNS ({read} tracked strategies, '
                 f'{len(clusters)} distinct main.py variants):']
        # Every cluster is parsed, but only the `limit` largest are described. The
        # unused-module list below has to be true of the whole population, not just the
        # part that fit in the prompt, or it would name a direction someone already took.
        all_imports, blind, shown = set(), 0, 0
        for count, example, source in sorted(clusters.values(), key=lambda c: -c[0]):
            try:
                imports, defs = _main_py_shape(source)
            except SyntaxError:
                if shown < limit:
                    lines.append(f'  * {count} strategies, e.g. {example}: does not parse')
                    shown += 1
                continue
            all_imports |= set(imports)
            if 'decide' not in defs:
                blind += count
            if shown < limit:
                who = f'{example}' if count == 1 else f'{count} strategies, e.g. {example}'
                lines.append(f'  * {who} ({len(source)} bytes)')
                lines.append(f'      imports: {", ".join(imports) or "(none)"}')
                lines.append(f'      top-level defs: {", ".join(defs) or "(none)"}')
                shown += 1
        if len(clusters) > shown:
            lines.append(f'  ... and {len(clusters) - shown} smaller variants.')
        if blind:
            # Same property MAIN_PY_IMPORTABILITY gates on: no top-level decide() means
            # backtest_strategy replays config thresholds instead of the real logic.
            lines.append(f'  ({blind} of these have no top-level decide(), so their own '
                         f'backtest never sees their logic -- do not copy that.)')
        unused = [m for m in SIGNAL_MODULES if m not in all_imports]
        lines.append('Signal modules in /opt/tools that NO tracked strategy imports: '
                     + (', '.join(unused) if unused else '(none -- all are in use)'))
        lines.append(_custom_config_keys(names))
        return '\n'.join(lines)
    except Exception as e:
        return f'(population census unavailable: {e})'


def _repo_fingerprint(strategy_path: Path):
    """(HEAD, porcelain status) for a strategy repo, or None if git cannot answer.

    Deliberately the same two questions monitor.revision_changed_anything asks, in the
    same order and with the same tools, so the retry loop below and monitor's own
    "did anything happen" gate can never disagree. If they diverged, this would either
    keep re-prompting a model whose work monitor was about to accept, or accept a
    revision monitor then discards as a no-op -- both worse than the bug being fixed.

    Returns None on any git failure rather than a sentinel value, and the caller treats
    None as "cannot tell, do not retry". Failing open matters: an unreadable repo is not
    evidence the model did nothing, and a retry loop that fires on it would burn every
    attempt and still hand monitor the same clone.

    Read BEFORE _save_revision_history writes .strategy-revision-history.json. The
    template gitignores that file, but lineages older than 2026-07-31 predate that
    .gitignore, and there it is untracked -- so on those, saving history first would make
    the tree dirty and every revision look successful.
    """
    def git(*args):
        try:
            r = subprocess.run(['git', '-C', str(strategy_path), *args],
                               capture_output=True, text=True)
        except Exception:
            return None
        return r.stdout if r.returncode == 0 else None

    head = git('rev-parse', 'HEAD')
    status = git('status', '--porcelain')
    if head is None or status is None:
        return None
    return (head.strip(), status.strip())


def _no_op_correction(strategy_path: Path) -> str:
    """Sent when a reply described edits that were never written to disk."""
    return (
        f'STOP -- you did not change anything.\n\n'
        f'`{strategy_path}` is byte-for-byte identical to what it was before your last '
        f'reply. No file was written, nothing was staged, and no commit exists. '
        f'Describing an edit is not making one: text in your reply does not reach the '
        f'filesystem, and a `git commit` line inside a code fence does not run. Only an '
        f'actual `write_file` or `exec` tool call changes this directory.\n\n'
        f'monitor.py reads the directory, never your summary. As things stand your '
        f'revision is discarded, this strategy starts as an unmodified copy with a random '
        f'threshold nudge, and the entire cycle slot is wasted.\n\n'
        f'Do it now, as tool calls:\n'
        f'  1. `write_file` the changes you just described -- config.json, and main.py too '
        f'if what you described was a change to the trading logic.\n'
        f'  2. `read_file` each path back and confirm the content you intended is really '
        f'there.\n'
        f'  3. Re-run `{_backtest_tool_name()}` on the strategy directory. Any number you '
        f'already quoted was measured on the unmodified code and does not describe your '
        f'revision.\n\n'
        f'Then reply, briefly, with what is now on disk.'
    )


def _main_py_digest(strategy_path: Path):
    """sha256 of the clone's main.py, or None if it cannot be read.

    Hashed from the working tree rather than asked of git, deliberately: the question is
    whether the file the strategy will actually run is the one it was cloned with, and a
    model that writes main.py and commits it moves HEAD without leaving the tree dirty.
    None means "cannot tell", and every caller treats that as "assume it changed".
    """
    try:
        if _DOMAIN.NAME == 'numerai':
            # The genome there is every *.py except main.py; a change to any of them is
            # the structural change an explore slot is for.
            h = hashlib.sha256()
            for p in sorted(strategy_path.glob('*.py')):
                if p.name != 'main.py':
                    h.update(p.name.encode() + p.read_bytes())
            return h.hexdigest()
        return hashlib.sha256((strategy_path / 'main.py').read_bytes()).hexdigest()
    except Exception:
        return None


def _main_py_at(strategy_path: Path, ref: str):
    """main.py's contents at a git ref, or None if git cannot answer.

    Same question monitor._main_py_at asks, and the answer has to agree with it: this is
    the baseline handed to DOMAIN.check_replayable, and check_replayable's verdict is a
    non-regression policy, so a different baseline is a different verdict.
    """
    if not ref:
        return None
    try:
        r = subprocess.run(['git', '-C', str(strategy_path), 'show', f'{ref}:main.py'],
                           capture_output=True, text=True)
    except Exception:
        return None
    return r.stdout if r.returncode == 0 else None


def _replayability_fault(strategy_path: Path, strategy_name: str, baseline_source):
    """The reason monitor.py would revert this main.py as unimportable, or None.

    Asked here, in-session, because monitor.py only asks after this subprocess has exited
    -- and by then the answer costs the whole revision. Every check monitor runs before
    this one is either free or already paid for; this one is a pure AST walk, so catching
    it here costs one LLM turn and no smoke run, against a discarded revision and a
    mechanical tweak if it goes uncaught.

    Deliberately calls the same DOMAIN.check_replayable monitor.py calls, with the same
    baseline, rather than reimplementing the whitelist: a stricter copy here would nag
    about files monitor would have accepted, and a looser one would let through exactly
    what this is for. None means no verdict or no fault -- and note check_replayable
    returns None for a lineage that was ALREADY unimportable, which is right: that
    revision is not made worse by staying so, and monitor will not revert it.
    """
    try:
        source = (strategy_path / 'main.py').read_text()
    except Exception:
        return None
    try:
        verdict = _DOMAIN.check_replayable(source, baseline_source, strategy_name)
    except Exception:
        return None     # a tooling fault must never manufacture a correction
    if verdict is not None and not verdict[0]:
        return verdict[1]
    return None


def _replayability_correction(reason: str) -> str:
    """Sent when main.py as written would be reverted for a top-level statement.

    The failure this prevents is specific and was costing whole revisions: asked to make
    main.py clean up on SIGTERM, the model writes `signal.signal(...)` or
    `atexit.register(...)` at module top level -- correct Python, correct fix, and a bare
    call expression, which the replay engine's importability walk rejects. monitor.py then
    reverts main.py to the parent's and falls back to a random tweak, so the revision is
    lost to a rule it was never told about. Two of the four smoke-test retries across the
    2026-08-19 cycles died exactly here.
    """
    return (
        f'Your main.py will be REVERTED as written, for a structural rule rather than '
        f'anything to do with your logic:\n\n'
        f'  {reason}\n\n'
        f'The replay engine imports this module to get your entry point, so importing it '
        f'must not RUN anything. The module top level may therefore contain only imports, '
        f'assignments, function and class definitions, the docstring, and the '
        f'`if __name__` guard. A bare call at top level -- `signal.signal(...)`, '
        f'`atexit.register(...)`, `sys.path.append(...)`, a logging setup line -- is a '
        f'call expression and is not allowed there, however harmless it looks.\n\n'
        f'This is a move, not a rewrite. Keep the behaviour: put the call inside a '
        f'top-level `def` (definitions are fine at top level; it is only the calling that '
        f'is not) and invoke that function from `main()`. For a signal handler that means '
        f'a `def _install_stop_handlers():` containing the `signal.signal(...)` lines, '
        f'called as the first thing main() does.\n\n'
        f'Note `sys.path = sys.path + [...]` in the template: written as an assignment '
        f'rather than `.append(...)` for this exact reason. Do not "tidy" it back.\n\n'
        f'Fix the line named above with `write_file`, change nothing else, and reply '
        f'briefly with what moved.'
    )


def _config_only_correction(strategy_path: Path) -> str:
    """Sent to an explore spawn whose revision touched config.json and nothing else.

    Domain-aware: the sdex text below references a population census and signal modules
    that only exist in the sdex explore prompt. The yield domain's explore prompt has
    neither -- no census is generated, and yield has no signal modules -- so the old
    text pointed the model at things that were not there. Prior emperor passes flagged
    this as low priority because "the model adapts", but the 2026-08-22 cycle log
    showed the explore spawn spending its whole budget on a config-only attempt before
    the correction ever fired, and the correction it eventually got still told it to
    "import a signal module" in a domain that has none.
    """
    if _DOMAIN.NAME == 'numerai':
        return (
            f'You changed config.json and nothing else -- model.py at `{strategy_path}` is '
            f'still the unmodified template.\n\n'
            f'This is an EXPLORE slot, and a knob change is the weakest thing it can '
            f'produce: every unrevised template spawn already gets mechanically seeded '
            f'knobs for free. Change the model itself in model.py (or a helper module '
            f'beside it): a target ensemble via data["train_target"], a different learner, '
            f'a feature-group scheme, a different neutralization, or the float risk '
            f'factors / country code in data["float_X"] / data["country"]. Then re-run '
            f'`backtest_numerai_strategy`, confirm `status` is "ok", and write the files '
            f'with `write_file` before you reply.\n\n'
            f'If you have looked again and are genuinely convinced the config-only change '
            f'is the better strategy here, say so explicitly and stop.'
        )
    if _DOMAIN.NAME == 'yield':
        return (
            f'You changed config.json and nothing else -- main.py at `{strategy_path}` is '
            f'still the unmodified template.\n\n'
            f'This is an EXPLORE slot, and a config-only change is the weakest thing it can '
            f'produce. Every unrevised template spawn already gets mechanically-seeded config '
            f'from monitor.py for free, so a config-only revision here has produced nothing '
            f'the population would not have had anyway.\n\n'
            f'So: rewrite main.py. The template\'s `{_entry_point()}()` is a simple '
            f'rate-ranker with a single edge threshold -- try a structurally different '
            f'allocation logic: a minimum-hold timer that varies with the rate gap, a '
            f'multi-venue allocation, a different ranking criterion, or a smarter '
            f'cost/benefit calculation for rotation. Put whatever parameters it needs in '
            f'config.json under names that say what they mean. Then re-run '
            f'`{_backtest_tool_name()}`, confirm `{_source_field()}` is '
            f'"main.py:{_entry_point()}" and that `excess_bp` is non-negative (zero matches '
            f'the null baseline), and write the '
            f'file with `write_file` before you reply.\n\n'
            f'If you have looked again and are genuinely convinced the config-only change '
            f'is the better strategy here, say so explicitly and stop -- but do not just '
            f'repeat the summary you already gave.'
        )
    if _DOMAIN.NAME == 'draftkings':
        return (
            f'You changed config.json and nothing else -- main.py at `{strategy_path}` is '
            f'still the unmodified template.\n\n'
            f'This is an EXPLORE slot, and a team_bias/threshold edit is the one thing it '
            f'is not for: monitor.py\'s seed_config and inject_experiments already plant '
            f'mechanical team biases on every unrevised spawn for free, so this revision '
            f'has produced nothing the population would not have had anyway.\n\n'
            f'So: rewrite main.py. `{_entry_point()}(game, record, state, config)` is '
            f'handed this strategy\'s own SETTLED history in `record` (\'LEAGUE:TEAM\' -> '
            f'bets, wins, pnl, edge) and the template does nothing with it -- deriving a '
            f'view from realized edge per team, requiring a minimum settled sample before '
            f'backing anyone, reading the spread or total against the moneyline, or '
            f'conditioning on league or start time are all changes that exist only in '
            f'code. Put whatever numbers that needs in config.json under names that say '
            f'what they mean, read with `config.get("key", <default>)`. Then re-run '
            f'`{_backtest_tool_name()}`, confirm `{_source_field()}` is '
            f'"main.py:{_entry_point()}" and that `trades` is above zero (a strategy that '
            f'never bets cannot be scored at all), and write the file with `write_file` '
            f'before you reply.\n\n'
            f'If you have looked again and are genuinely convinced the config-only change '
            f'is the better strategy here, say so explicitly and stop -- but do not just '
            f'repeat the summary you already gave.'
        )
    if _DOMAIN.NAME == 'dknfl':
        return (
            f'You changed config.json and nothing else -- main.py at `{strategy_path}` is '
            f'still the unmodified template.\n\n'
            f'This is an EXPLORE slot, and a knob edit is the one thing it is not for: '
            f'monitor.py\'s seed_config and inject_experiments already draw fresh stacking, '
            f'upside and Vegas settings for every unrevised spawn, so this revision has '
            f'produced nothing the population would not have had anyway.\n\n'
            f'So: rewrite main.py. The template\'s projection is a blend of season '
            f'average and recent form scaled by the Vegas implied total, plus an upside '
            f'term -- try a structurally different one: a usage- or salary-trend model, '
            f'game-stack construction around the highest-total game, pricing players by '
            f'how far their salary lags their recent form, a ceiling built from each '
            f'player\'s best games rather than his variance, or learning from `record` '
            f'which of this strategy\'s own choices paid. Put whatever numbers that needs '
            f'in config.json under names that say what they mean, read with '
            f'`config.get("key", <default>)`. Then re-run `{_backtest_tool_name()}`, '
            f'confirm `{_source_field()}` is "main.py:{_entry_point()}" and that '
            f'`invalid` is 0, and write the file with `write_file` before you reply.\n\n'
            f'If you have looked again and are genuinely convinced the config-only change '
            f'is the better strategy here, say so explicitly and stop -- but do not just '
            f'repeat the summary you already gave.'
        )
    # sdex (default): the explore prompt includes a population census listing unused
    # signal modules, so the references below are correct for that domain. Non-sdex
    # domains that do not include a census (null, forecast, kalshi, maker) will see a
    # stale reference, but the core message (rewrite main.py, not just config) is
    # domain-correct and the model adapts -- those domains are dormant.
    return (
        f'You changed config.json and nothing else -- main.py at `{strategy_path}` is '
        f'still the unmodified template.\n\n'
        f'This is an EXPLORE slot, and a threshold change is the one thing it is not for. '
        f'Every unrevised template spawn already gets a mechanically-seeded band from '
        f'monitor.py for free, so a config-only revision here has produced nothing the '
        f'population would not have had anyway. The unused /opt/tools signal modules '
        f'named in the census above are the open directions, and wiring one in is a '
        f'change that can only be made in main.py.\n\n'
        f'So: rewrite main.py. Import a signal module, compute it once per tick in '
        f"main()'s loop, store it in `state`, and read it back inside `{_entry_point()}()` to gate "
        f'or size the trade -- never fetch from inside {_entry_point()}() itself. Put whatever '
        f'number it needs in config.json under a name that says what it means. Then re-run '
        f'`{_backtest_tool_name()}`, confirm `{_source_field()}` is "main.py:{_entry_point()}" and that '
        f'`trades` is above zero, and write the file with `write_file` before you reply.\n\n'
        f'If you have looked again and are genuinely convinced the config-only change is '
        f'the better strategy here, say so explicitly and stop -- but do not just repeat '
        f'the summary you already gave.'
    )


def _smoke_test_correction(reason: str) -> str:
    """Sent back for one extra turn when monitor.py's post-hoc smoke test failed.

    The smoke test runs main.py as main() would run it in production -- not just
    imports decide() the way backtest_forecast_strategy/backtest_strategy does -- and it
    only runs in monitor.py, after this session has already exited once. This is the
    only way the model ever finds out that backtest passing and beats_null/beats_buy_hold
    being true was not the same as the file actually running. Quotes the exact failure
    monitor.py logged, since a vague "it didn't work" would waste the one retry on the
    model guessing at what broke instead of fixing it.

    States the top-level-statement rule outright. It is written in the template's module
    docstring, but a revision that rewrote main.py has often replaced that docstring, and
    a retry that never sees the rule reaches for `signal.signal(...)` or
    `atexit.register(...)` at top level -- which check_replayable rejects, so the retry is
    spent and the whole revision reverted for a fault the correction never warned about.
    That was 2 of the 4 retries across the 2026-08-19 cycles.
    """
    return (
        f"Your revision was committed, but monitor.py's smoke test failed:\n\n"
        f'  {reason}\n\n'
        f'That smoke test actually starts main.py as a standalone process the way '
        f'production does, runs it for 120s, then SIGTERMs it -- a different and stricter '
        f'check than the backtest tool you already ran, which only imports your entry '
        f'point and proves nothing about whether the file still runs. Common causes: the '
        f"rewrite dropped main() or the `if __name__ == '__main__':` guard entirely (the "
        f'file defines functions and exits immediately with no output); it kept them but '
        f'broke something in the process itself -- a forgotten import, a NameError, an '
        f'exception before the first state save; or it never cleaned up on the way out, '
        f'because Python kills the process on SIGTERM without running `finally` unless a '
        f'handler is installed.\n\n'
        f'ONE CONSTRAINT ON YOUR FIX, and it is the one that most often wastes this '
        f'retry: the module top level may contain ONLY imports, assignments, function and '
        f'class definitions, the docstring, and the `if __name__` guard. A bare call at '
        f'top level -- `signal.signal(...)`, `atexit.register(...)`, `sys.path.append(...)` '
        f'-- makes the file unimportable to the replay engine, and the revision gets '
        f'reverted for that instead, whether or not it fixed the failure above. Anything '
        f'you need to run at startup goes in a function that main() calls.\n\n'
        f'Read main.py back with `read_file`, fix whatever the error above points at '
        f'without discarding your actual strategy logic, and write the corrected file. '
        f'This is your last attempt this cycle -- if it fails again the whole revision '
        f'is discarded and replaced with a mechanical tweak.' + (
        '\n\nNUMERAI NOTE: in this domain the smoke test also runs your genome -- '
        'main.py\'s selfcheck calls fit() and predict() from model.py on a few thousand '
        'rows with a 100s limit, as an unprivileged user. A "genome selfcheck failed" '
        'reason points at model.py (or a helper it imports), not at main.py: fix it there.'
        if _DOMAIN.NAME == 'numerai' else '')
    )


def retry_after_smoke_failure(strategy_name: str, reason: str = '',
                              before_head: str = '') -> None:
    """One bounded extra turn after monitor.py's post-hoc main.py smoke test fails.

    Distinct from the in-session retry loop inside revise_strategy (which only fires for
    "wrote nothing" / "config-only", both detectable before that subprocess exits): the
    smoke test itself only runs in monitor.py, after the revision subprocess has already
    exited and main.py has already been checked out to a fresh branch. The only way to
    get the failure back to the model is a second invocation reusing the persisted
    conversation, so it can see exactly what it wrote and why -- rather than starting
    over with the original task prompt, which is what a fresh revise_strategy call would
    do. monitor.py calls this at most once per revision; see its call site for the bound.
    """
    strategy_path = STRATEGIES_DIR / strategy_name
    print(f'[revise-strategy-retry] {strategy_name}')
    messages = _load_revision_history(strategy_path)
    if len(messages) <= 1:
        # Nothing but the system prompt -- e.g. the history file is missing or was
        # never written. No real conversation exists to append the correction to.
        print(f'[revise-strategy-retry] {strategy_name}: no revision history to retry '
              f'against')
        sys.exit(1)
    messages.append({'role': 'user', 'content': _smoke_test_correction(reason)})
    _start_charged_revision()
    reply = run_turn(messages)
    print(reply)
    # The retry's own gate, and the reason `before_head` is passed in at all. This is the
    # last attempt monitor.py will allow, and the fix it is most likely to reach for --
    # installing a signal handler so `finally` runs -- is the one that gets written at
    # module top level and reverted for being unimportable. Catching that here costs one
    # more LLM turn; not catching it costs the revision, because the next thing that looks
    # at this file is monitor.py's revert. No second smoke run is involved either way:
    # check_replayable is a pure AST walk, and monitor re-runs the smoke test regardless.
    if not reply.startswith('[error:'):
        fault = _replayability_fault(strategy_path, strategy_name,
                                     _main_py_at(strategy_path, before_head))
        if fault:
            print(f'[revise-strategy-retry] {strategy_name} would be reverted as '
                  f'unimportable ({fault}); asking once for it to be moved')
            messages.append({'role': 'user',
                             'content': _replayability_correction(fault)})
            reply = run_turn(messages)
            print(reply)
    _save_revision_history(strategy_path, messages)
    if reply.startswith('[error:'):
        print(reply, file=sys.stderr)
        sys.exit(1)


def _load_revision_history(strategy_path: Path) -> list:
    history_file = strategy_path / REVISION_HISTORY_FILENAME
    if history_file.exists():
        with open(history_file) as f:
            return json.load(f)
    return [{'role': 'system', 'content': REVISION_SYSTEM_PROMPT}]


def _save_revision_history(strategy_path: Path, messages: list) -> None:
    """Persist history to the strategy's own directory, capped to the last
    REVISION_HISTORY_MAX_MESSAGES messages (plus the leading system message,
    if present) so it doesn't grow unbounded across revision cycles.
    """
    keep_from = 1 if messages and messages[0].get('role') == 'system' else 0
    trimmed = messages[:keep_from] + messages[keep_from:][-REVISION_HISTORY_MAX_MESSAGES:]
    history_file = strategy_path / REVISION_HISTORY_FILENAME
    with open(history_file, 'w') as f:
        json.dump(trimmed, f)


# How a refine checks that it beat its parent, per domain. Every refine prompt ends with
# _refine_goal's text, so the goal is stated once for all domains and cannot drift apart
# the way the per-domain prompts did.
_REFINE_EVIDENCE = {
    'null': "use `exec` to replay the parent's unchanged rule and yours over the same "
            "published flips, following TESTING A RULE in your instructions (choose on the "
            "older 70%, test once on the newest 30%)",
    'numerai': "run `backtest_numerai_strategy` on the parent's unchanged model.py and "
               "on yours",
    'forecast': "run `backtest_forecast_strategy` on the parent's unchanged code and on "
                "yours",
    'kalshi': "run `backtest_kalshi_strategy` on the parent's unchanged code and on yours",
    'yield': "run `backtest_yield_strategy` on the parent's unchanged code and on yours",
    'sdex_maker': "run `backtest_maker_strategy` (or `sweep_maker_config`) on the "
                  "parent's unchanged code and on yours",
    'draftkings': "run `backtest_draftkings_strategy` on the parent's unchanged code and "
                  "on yours",
    'dknfl': "run `backtest_dknfl_strategy` on the parent's unchanged code and on yours",
}
_REFINE_EVIDENCE_DEFAULT = ("run `backtest_strategy` on the parent's unchanged code and "
                            "on yours")


def _fmt_score(value) -> str:
    try:
        return f'{float(value):g}'
    except (TypeError, ValueError):
        return str(value)


def _anti_signal_note(parent_name):
    """The refine target when the parent is ANTI-SIGNAL (monitor.py's ANTI_SIGNAL_T):
    reliably wrong, which is evidence, not failure. '' when it is not, or the domain has
    no signal(). Reads DOMAIN.signal itself so monitor's argv seam stays as it is."""
    fn = getattr(_DOMAIN, 'signal', None)
    try:
        threshold = float(os.environ.get('ANTI_SIGNAL_T', getattr(_DOMAIN, 'ANTI_SIGNAL_T', 0.0)))
    except ValueError:
        threshold = 0.0
    if threshold <= 0 or not callable(fn):
        return ''
    try:
        sig = fn(parent_name, str(domain.STRATEGIES_DIR / parent_name), None)
    except Exception:
        sig = None
    if not sig or sig[0] > -threshold:
        return ''
    t, n = sig
    return (f'`{parent_name}` is CONSISTENTLY WRONG: its decisions measure t = {t:+.1f} '
            f'against the no-skill baseline over {n} samples. Being reliably wrong is as '
            f'strong a signal as being reliably right -- the parent has found something '
            f'real and is using it backwards, which is why it was chosen as your parent '
            f'despite its low score. Work out what it is detecting and why it lands on the '
            f'wrong side. Simply inverting its decisions is the floor (the loop builds '
            f'that mirror image mechanically), not the goal: your clone has to score '
            f'higher than the parent inverted would.')


def _refine_goal(parent_name, parent_score, leaderboard) -> str:
    """The goal every refine prompt ends with: beat the top score, not a good-enough one.

    Added 2026-12-15. Before it, each domain's refine prompt said only "revise the clone
    however you think will improve on its parent", and a null refine of the leader spent
    the whole slot on an incremental file reader that made pick-for-pick the same calls
    as its parent (clone_4a7e5318491c: 8557 of 8557 identical).
    """
    top_name, top_score = None, None
    try:
        scored = [(float(v), k) for k, v in (leaderboard or {}).items()]
        if scored:
            top_score, top_name = max(scored)
    except (TypeError, ValueError):
        pass
    try:
        parent_is_top = top_score is None or float(parent_score) >= top_score
    except (TypeError, ValueError):
        parent_is_top = top_name in (None, parent_name)
    if parent_is_top:
        target = (f'`{parent_name}` holds the top score on the leaderboard '
                  f'({_fmt_score(parent_score)}). Your clone has to score higher than '
                  f'that.')
    else:
        target = (f'`{parent_name}` scored {_fmt_score(parent_score)} this cycle; the top '
                  f'of the leaderboard is `{top_name}` at {_fmt_score(top_score)}. Your '
                  f'clone has to score higher than its parent, and the real target is the '
                  f'top score.')
    evidence = _REFINE_EVIDENCE.get(_DOMAIN.NAME, _REFINE_EVIDENCE_DEFAULT)
    anti = _anti_signal_note(parent_name)
    if anti:
        target = anti
    return (
        f'THE GOAL. This system is trying to beat the top score, not to reach a '
        f'good-enough one. {target} Matching the parent is not success.\n\n'
        f'A clone that ends up making the same decisions as its parent adds nothing to '
        f'the population, however much cleaner, faster or sturdier its code is. '
        f'Refactoring, speed-ups and error handling may come along with your change but '
        f'do not count as the improvement: change what the strategy decides.\n\n'
        f'Before committing, {evidence}, and give both results in your final message. '
        f'If nothing you try beats the parent on that evidence, commit the most promising '
        f'change you found anyway and say plainly that it did not beat the parent. Do not '
        f'leave the clone deciding exactly as its parent does.'
    )


def _refine_prompt(strategy_name, parent_name, strategy_path, parent_score,
                   leaderboard, price_line) -> str:
    """The clone case: a parent with a real track record to improve on.

    Used to be kept character-for-character as a control arm against _explore_prompt.
    See the "freeze was lifted" note above _build_sdex_revision_system_prompt.
    """
    parent_path = STRATEGIES_DIR / parent_name
    parent_config = _read_json(parent_path / 'config.json', {})
    parent_state = _read_json(parent_path / 'state.json', {})
    trade_tail = _tail_lines(TRADES_DIR / f'{parent_name}.log')
    clone_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}`. It has not started trading yet.\n\n'
        f'{price_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s current state.json: {json.dumps(parent_state)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f"Parent `{parent_name}`'s most recent trades:\n{trade_tail}\n\n"
        f"The clone's main.py (identical to the parent's right now -- this is what you'd "
        f"edit to change trading logic, not just config.json):\n```python\n{clone_main_py}\n```\n\n"
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running, including any you revised in previous cycles): {json.dumps(leaderboard)}\n\n'
        f'Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), then commit your changes to a new git branch inside that directory. '
        f'Any buy_below/sell_above you set must be anchored to the current price above, '
        f'not to an assumed or remembered price level.'
    )


def _explore_prompt(strategy_name, strategy_path, leaderboard, price_line) -> str:
    """The template-spawn case: no parent, so the job is to differ from the incumbents.

    Everything the refine prompt says about a parent is either absent or meaningless
    here -- a template spawn's `parent` is itself, its state.json is empty and its trade
    log does not exist. Before this prompt existed, the refine text was used anyway and
    the model was told "A new clone `seed_x` of `seed_x` was just created", then handed
    an empty state and a config whose buy_below == sell_above == 0.0.
    """
    own_config = _read_json(strategy_path / 'config.json', {})
    own_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh, '
        f'unmodified checkout of /opt/template_repo -- NOT a clone of any existing '
        f'strategy. It has no parent, no trade history and no track record, so there is '
        f'nothing here to improve on. Your job this time is EXPLORATION: give the '
        f'population a strategy that is structurally different from what it already '
        f'runs.\n\n'
        f'{price_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'Note the template ships buy_below and sell_above at 0.0, which never trades. '
        f'monitor.py checks the config you leave behind: `name` must still be exactly '
        f'"{strategy_name}", `schema_version` and `trade_amount_usd` must still be '
        f'present and positive, and both thresholds must be present, positive, '
        f'buy_below < sell_above, and within 50% of the current price above. Even if '
        f'your logic does not use plain thresholds at all, you must still leave a sane '
        f'band anchored to that price -- otherwise monitor discards your config and '
        f'rebuilds it from scratch at price*0.98 / price*1.02.\n\n'
        f'CONFIG.JSON IS YOURS TO EXTEND beyond those required keys -- nothing here '
        f'validates it against a schema, and the entire config dict reaches your '
        f'`decide(price, history, state, config)` unchanged, in '
        f'live trading and backtest_strategy alike. A period, a lookback, a '
        f'stop-loss/take-profit percentage, a position-sizing fraction, a cooldown -- '
        f'whatever your logic needs belongs in config.json under a name that says what '
        f'it means, not hardcoded in main.py. Inventing a genuinely new parameter is a '
        f'good outcome for this slot; a knob there is visible to every descendant\'s '
        f'later revision, unlike the same number buried in main.py. Two rules:\n'
        f'  * ALWAYS read your own keys as `config.get("your_key", <sensible '
        f'default>)`, never `config["your_key"]` -- a KeyError on the first tick fails '
        f'the smoke test and is reverted.\n'
        f'  * Do not rename, repurpose or drop `name`, `schema_version`, `buy_below`, '
        f'`sell_above` or `trade_amount_usd` -- monitor and the shared tools read those. '
        f'Add alongside them, and remove only keys you introduced yourself and no longer '
        f'use.\n\n'
        f'Its main.py (the unmodified template -- a starting point, not a parent\'s '
        f'proven code, so you are free to restructure it):\n'
        f'```python\n{own_main_py}\n```\n\n'
        f'{_population_census()}\n\n'
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'Write something the census above shows the population is NOT already doing -- '
        f'a threshold nudge is a wasted slot here, since every unrevised template spawn '
        f'gets one for free. The unused signal modules named above are the concrete '
        f'open directions. Whatever you write, a top-level `decide()` must remain '
        f'importable (decide_source "main.py:decide", not "config-thresholds") and '
        f'beats_buy_hold must come back true -- for a strategy with no track record '
        f'that is the entire acceptance test, so run backtest_strategy and iterate '
        f'until it passes.\n\n'
        f'Commit your changes to a new git branch inside `{strategy_path}` when done.'
    )


def _refine_prompt_forecast(strategy_name, parent_name, strategy_path, parent_score,
                            leaderboard, tick_line) -> str:
    """The forecast domain's clone case. Parallel to _refine_prompt, minus every
    concept (price, trade_amount_usd) that has no forecast-domain meaning."""
    parent_path = STRATEGIES_DIR / parent_name
    parent_config = _read_json(parent_path / 'config.json', {})
    parent_state = _read_json(parent_path / 'state.json', {})
    forecast_tail = _tail_lines(TRADES_DIR / f'{parent_name}.log')
    clone_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}`. It has not made a forecast yet.\n\n'
        f'{tick_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s current state.json (forecasts_made/brier_sum/"
        f"base_brier_sum -- a running tally, lower brier_sum per forecast is better): "
        f"{json.dumps(parent_state)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f"Parent `{parent_name}`'s most recent resolved forecasts:\n{forecast_tail}\n\n"
        f"The clone's main.py (identical to the parent's right now -- this is what you'd "
        f"edit to change forecasting logic, not just config.json):\n"
        f"```python\n{clone_main_py}\n```\n\n"
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running, including any you revised in previous cycles): {json.dumps(leaderboard)}\n\n'
        f'Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), then commit your changes to a new git branch inside that directory.'
    )


def _refine_prompt_null(strategy_name, parent_name, strategy_path, parent_score,
                       leaderboard, tick_line) -> str:
    """The null domain's clone case. Parallel to _refine_prompt_forecast, minus every
    concept (price, trade_amount_usd, an independent judge) it has no meaning for."""
    parent_path = STRATEGIES_DIR / parent_name
    parent_config = _read_json(parent_path / 'config.json', {})
    parent_state = _read_json(parent_path / 'state.json', {})
    answer_tail = _tail_lines(TRADES_DIR / f'{parent_name}.log')
    clone_main_py = _read_text(strategy_path / 'main.py')
    try:
        import domain_null
        right, wrong = domain_null.judged_tally(parent_name)
        judged_line = (f"Parent `{parent_name}`'s judged picks over the scoring window: "
                       f"{right} correct, {wrong} wrong.\n")
    except Exception:
        judged_line = ''
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}`. It has not made a pick yet.\n\n'
        f'{tick_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s state.json (bookkeeping only; it is not what is "
        f"scored): {json.dumps(parent_state)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f'{judged_line}'
        f"Parent `{parent_name}`'s most recent picks:\n{answer_tail}\n\n"
        f"The clone's main.py (identical to the parent's right now -- this is what you'd "
        f"edit to change the picking logic, not just config.json):\n"
        f"```python\n{clone_main_py}\n```\n\n"
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running, including any you revised in previous cycles): {json.dumps(leaderboard)}\n\n'
        f'Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), then commit your changes to a new git branch inside that directory.'
    )


def _explore_prompt_null(strategy_name, strategy_path, leaderboard, tick_line) -> str:
    """The null domain's template-spawn case. Parallel to _explore_prompt_forecast.

    Omits _population_census() for the same reason that one does: the census is
    sdex-specific machinery built around a population with months of accumulated
    variety, and this domain ships with one knob.
    """
    own_config = _read_json(strategy_path / 'config.json', {})
    own_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh, '
        f'unmodified checkout of /opt/template_repo_null -- NOT a clone of any existing '
        f'strategy. It has no parent, no pick history and no track record, so there '
        f'is nothing here to improve on. Your job this time is EXPLORATION: give the '
        f'population a strategy that is structurally different from what it already '
        f'runs.\n\n'
        f'{tick_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'monitor.py checks the config you leave behind: `name` must still be exactly '
        f'"{strategy_name}" and `lookback` must be an integer from 1 to 4096. Even if '
        f'your logic does not use `lookback` at all, leave it in range -- otherwise '
        f'monitor repairs it back to a safe default.\n\n'
        f'CONFIG.JSON IS YOURS TO EXTEND beyond those keys -- nothing validates it '
        f'against a schema, and the whole dict reaches your `decide(round_no, flips, '
        f'state, config)` unchanged. Whatever your logic needs belongs in config.json '
        f'under a name that says what it means, not hardcoded in main.py. Two rules:\n'
        f'  * ALWAYS read your own keys as `config.get("your_key", <sensible '
        f'default>)`, never `config["your_key"]` -- a KeyError on the first tick fails '
        f'the smoke test and is reverted.\n'
        f'  * Do not rename, repurpose or drop `name` or `lookback`. Add alongside '
        f'them.\n\n'
        f'Its main.py (the unmodified template -- a starting point, not a parent\'s '
        f'proven code, so you are free to restructure it, but keep main() and its '
        f'`__main__` guard):\n```python\n{own_main_py}\n```\n\n'
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'Different is checked, by decisions and not by code: monitor.py replays yours and '
        f'every running strategy over the published flips, and throws yours away if it '
        f'picks the same as any one of them on 99% of rounds or more. Reading the others '
        f'to learn what is taken is fine; shipping one of their rules is a wasted '
        f'revision.\n\n'
        f'Note that a structurally different strategy still has to beat the score the '
        f'template already gets -- being different is the job, but being worse is still '
        f'worse. Commit your changes to a new git branch inside `{strategy_path}` when '
        f'done.'
    )


def _refine_prompt_yield(strategy_name, parent_name, strategy_path, parent_score,
                         leaderboard, venue_line) -> str:
    """The yield domain's clone case.

    Shows the parent's log rather than its state.json numbers, because the log is what
    the parent was actually scored on -- its allocations, what they cost and how long it
    held them. Quoting `nav` and `apy_bp` as though they were the result would teach the
    model to optimize the one thing that is not read.
    """
    parent_path = STRATEGIES_DIR / parent_name
    parent_config = _read_json(parent_path / 'config.json', {})
    parent_state = _read_json(parent_path / 'state.json', {})
    allocation_tail = _tail_lines(TRADES_DIR / f'{parent_name}.log')
    clone_main_py = _read_text(strategy_path / 'main.py')
    # `history` is the raw rolling NAV window, the single largest thing in this file and
    # of no interest to a revision: it is the strategy's own estimate, not its score.
    parent_state = {k: v for k, v in parent_state.items() if k != 'history'}
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}`. It has not allocated anything yet.\n\n'
        f'{venue_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s current state.json (its own bookkeeping -- `nav` and "
        f"`apy_bp` are the strategy's estimate of itself and are NOT what it is scored "
        f"on; the rolling window is omitted here): {json.dumps(parent_state)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f"Parent `{parent_name}`'s most recent allocation events -- this log IS what it "
        f"was scored on:\n{allocation_tail}\n\n"
        f"The clone's main.py (identical to the parent's right now -- this is what you'd "
        f"edit to change the allocation logic, not just config.json):\n"
        f"```python\n{clone_main_py}\n```\n\n"
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running, including any you revised in previous cycles): '
        f'{json.dumps(leaderboard)}\n\n'
        f'Scores near {_FACTS["starting_score"]:.0f} mean the strategy is tracking the '
        f'null; well below it means it either paid for rotations that did not pay off or '
        f'spent time out of the market. Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), then commit your changes to a new git branch '
        f'inside that directory.'
    )


def _explore_prompt_yield(strategy_name, strategy_path, leaderboard, venue_line) -> str:
    """The yield domain's template-spawn case.

    Omits _population_census() for the same reason the null and forecast ones do: the
    census is sdex-specific machinery built around a population with months of
    accumulated variety.
    """
    own_config = _read_json(strategy_path / 'config.json', {})
    own_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh, '
        f'unmodified checkout of /opt/template_repo_yield -- NOT a clone of any existing '
        f'strategy. It has no parent, no allocation history and no track record, so there '
        f'is nothing here to improve on. Your job this time is EXPLORATION: give the '
        f'population a strategy that is structurally different from what it already '
        f'runs.\n\n'
        f'{venue_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'monitor.py checks the config you leave behind: `name` must still be exactly '
        f'"{strategy_name}", and {", ".join(_FACTS["knobs"])} must all be present and '
        f'within range. Even if your logic does not use a plain rate threshold at all, '
        f'you must still leave those knobs in range -- otherwise monitor repairs them '
        f'back to safe defaults.\n\n'
        f'CONFIG.JSON IS YOURS TO EXTEND beyond those keys -- nothing validates it '
        f'against a schema, and the whole dict reaches your `choose(rows, current, '
        f'state, config, now)` unchanged. A minimum hold that varies with how far apart '
        f'the top two venues are, a rule that only ever moves within one asset, a '
        f'preference for depth over rate -- whatever your logic needs belongs in '
        f'config.json under a name that says what it means, not hardcoded in main.py. '
        f'Two rules:\n'
        f'  * ALWAYS read your own keys as `config.get("your_key", <sensible '
        f'default>)`, never `config["your_key"]` -- a KeyError on the first tick fails '
        f'the smoke test and is reverted.\n'
        f'  * Do not rename, repurpose or drop the validated knobs above. Add alongside '
        f'them.\n\n'
        f'Its main.py (the unmodified template -- a starting point, not a parent\'s '
        f'proven code, so you are free to restructure it, but keep main(), its '
        f'`__main__` guard, the SIGTERM handler and the shape of what it logs):\n'
        f'```python\n{own_main_py}\n```\n\n'
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'Note that a structurally different strategy still has to beat the null, which '
        f'every strategy gets for free by allocating once and sitting still. Being '
        f'different is the job; being different and worse is still worse. The cheapest '
        f'way to be worse is to rotate more than the rate differences justify. '
        f'Whatever you write, a top-level `choose()` must remain importable -- '
        f'`backtest_yield_strategy` reports `source` as "main.py:choose", not a '
        f'fallback -- and `excess_bp` should be non-negative (zero matches '
        f'the null baseline; positive means beating it). Run '
        f'`backtest_yield_strategy` and iterate until it passes; if the backtester '
        f'returns null (not enough recorded venue history yet on a new container), '
        f'that is not a fault in your strategy, but verify `source` is "main.py:choose" '
        f'whenever a result is returned. Commit your changes to a new git branch inside '
        f'`{strategy_path}` when done.'
    )


def _explore_prompt_forecast(strategy_name, strategy_path, leaderboard, tick_line) -> str:
    """The forecast domain's template-spawn case. Parallel to _explore_prompt.

    Omits _population_census() on purpose: that census (main.py clustering, unused
    SIGNAL_MODULES, custom config-key counts) is sdex-specific machinery built around a
    population that has had months to accumulate variety. This domain has one real knob
    so far (confidence_gain) -- not enough population diversity yet to make a census
    worth the tokens. Worth adding if/when this domain accumulates its own varied
    population, not before (see FUTURE.md's own rule about building abstractions against
    one example).
    """
    own_config = _read_json(strategy_path / 'config.json', {})
    own_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh, '
        f'unmodified checkout of /opt/template_repo_forecast -- NOT a clone of any '
        f'existing strategy. It has no parent, no forecast history and no track record, '
        f'so there is nothing here to improve on. Your job this time is EXPLORATION: '
        f'give the population a strategy that is structurally different from what it '
        f'already runs.\n\n'
        f'{tick_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'monitor.py checks the config you leave behind: `name` must still be exactly '
        f'"{strategy_name}", `questions_per_tick` must be a positive integer (at most '
        f'{_FACTS["max_questions_per_tick"]}), and `confidence_gain` must be in '
        f'[0, {_FACTS["max_confidence_gain"]}]. Even if your logic does not use '
        f'a plain linear gain at all, you must still leave those two knobs in range -- '
        f'otherwise monitor repairs them back to safe defaults.\n\n'
        f'CONFIG.JSON IS YOURS TO EXTEND beyond those two required keys -- nothing here '
        f'validates it against a schema, and the entire config dict reaches your '
        f'`decide(feature, history, state, config)` unchanged, in live running and '
        f'backtest_forecast_strategy alike. A nonlinearity\'s shape, a confidence '
        f'threshold below which you hedge toward 0.5, an ensemble weight -- whatever '
        f'your logic needs belongs in config.json under a name that says what it means, '
        f'not hardcoded in main.py. Two rules:\n'
        f'  * ALWAYS read your own keys as `config.get("your_key", <sensible '
        f'default>)`, never `config["your_key"]` -- a KeyError on the first tick fails '
        f'the smoke test and is reverted.\n'
        f'  * Do not rename, repurpose or drop `name`, `schema_version`, '
        f'`questions_per_tick` or `confidence_gain` -- monitor and the shared tally in '
        f'state.json read those. Add alongside them.\n\n'
        f'Its main.py (the unmodified template -- a starting point, not a parent\'s '
        f'proven code, so you are free to restructure it):\n'
        f'```python\n{own_main_py}\n```\n\n'
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'Whatever you write, a top-level `decide()` must remain importable '
        f'(backtest_forecast_strategy must report decide_source "main.py:decide", not '
        f'anything else) and beats_null must come back true -- for a strategy with no '
        f'track record that is the entire acceptance test, so run '
        f'backtest_forecast_strategy and iterate until it passes.\n\n'
        f'Commit your changes to a new git branch inside `{strategy_path}` when done.'
    )


def _refine_prompt_kalshi(strategy_name, parent_name, strategy_path, parent_score,
                          leaderboard, tick_line) -> str:
    """The kalshi domain's clone case. Parallel to _refine_prompt_forecast, but written
    out in full (see _build_kalshi_revision_system_prompt's docstring for why a
    one-liner here is a known failure mode, not a safe default to copy)."""
    parent_path = STRATEGIES_DIR / parent_name
    parent_config = _read_json(parent_path / 'config.json', {})
    parent_state = _read_json(parent_path / 'state.json', {})
    forecast_tail = _tail_lines(TRADES_DIR / f'{parent_name}.log')
    clone_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}` (a git checkout of the strategy code). It has not started '
        f'forecasting yet.\n\n'
        f'{tick_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s current state.json: {json.dumps(parent_state)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f"Parent `{parent_name}`'s most recent log lines (a mix of 'forecast' entries "
        f"it wrote and 'resolution' entries kalshi_reconcile.py appended once a market "
        f"settled -- join them on `ticker` to see which bets paid off):\n{forecast_tail}\n\n"
        f"The clone's main.py (identical to the parent's right now -- this is what "
        f"you'd edit to change forecasting logic, not just config.json):\n"
        f"```python\n{clone_main_py}\n```\n\n"
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running, including any you revised in previous cycles): {json.dumps(leaderboard)}\n\n'
        f'Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), then run backtest_kalshi_strategy to check your change before '
        f'committing, and commit to a new git branch inside that directory when done.'
    )


def _explore_prompt_kalshi(strategy_name, strategy_path, leaderboard, tick_line) -> str:
    """The kalshi domain's template-spawn case. Parallel to _explore_prompt_forecast --
    omits _population_census() for the same reason (sdex-specific machinery built
    around months of population variety this domain does not have yet)."""
    own_config = _read_json(strategy_path / 'config.json', {})
    own_main_py = _read_text(strategy_path / 'main.py')
    categories = ', '.join(_FACTS['known_categories'])
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh, '
        f'unmodified checkout of /opt/template_repo_kalshi -- NOT a clone of any '
        f'existing strategy. It has no parent, no forecast history and no track '
        f'record, so there is nothing here to improve on. Your job this time is '
        f'EXPLORATION: give the population a strategy that reads something genuinely '
        f'different from what it already does.\n\n'
        f'{tick_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'`category_filter` must be one of: {categories}. Switching to a category '
        f'nobody in the population is currently using is itself a real exploration '
        f'move -- it changes which markets kalshi_recorder.py caches for this strategy '
        f'to read, not just a magnitude tweak.\n\n'
        f'Its main.py (the unmodified template -- a starting point, not a parent\'s '
        f'proven code, so you are free to restructure it):\n'
        f'```python\n{own_main_py}\n```\n\n'
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'The template\'s default decide() only ever reads this ticker\'s own recent '
        f'price drift (momentum). Real, orthogonal signal -- volume trend, spread '
        f'width, or something read from outside kalshi_recorder.py entirely -- is the '
        f'concrete open direction; a bare confidence_gain nudge is a wasted slot here, '
        f'the same way a threshold nudge is on the sdex population. Whatever you write, '
        f'a top-level `decide()` must remain importable: run backtest_kalshi_strategy '
        f'and check decide_source is "main.py:decide", not "config-thresholds", before '
        f'trusting any of its other numbers. beats_null being false is not automatically '
        f'a failure here -- real Kalshi markets are efficiently priced and beating the '
        f'market\'s own price is a genuinely hard bar, harder than domain_forecast\'s '
        f'synthetic one -- but an importable decide() is not optional.\n\n'
        f'Commit your changes to a new git branch inside `{strategy_path}` when done.'
    )


# Shared tails for the two maker prompts. Kept as module constants rather than inlined
# twice: the refine and explore paths must describe the same measured facts, and the last
# time they drifted apart the explore path spent weeks telling spawns to write a decide()
# the maker domain has never called.
_MAKER_BASIS_BRIEF = (
    'A SIGNAL THE POPULATION IS NOT USING. `book` now carries `cex_mid`, `basis_bp` and '
    '`tradeable_bp` alongside the order-book fields, in live trading and in '
    '`backtest_maker_strategy` alike (they were dropped from the replay until 2026-09-04, '
    'which is why nothing in the population uses them -- anything built on them used to '
    'score as noise). `basis_bp` is (dex_mid - cex_mid) / cex_mid * 1e4, and the DEX mid '
    'mean-reverts toward the CEX mid. Measured over 41.7k recorded rows: a DEX cheap by '
    '3-20 bp is followed by +0.98 bp over the next 5 minutes, a DEX rich by 3-20 bp by '
    '-0.46 bp. The sign held in all four quarters of the window.\n\n'
    'What was replayed over 14 days (18,935 rows / 434,561 trades), so you do not have to '
    'rediscover it:\n'
    '  * SKEWING the quote by the forecast DOES NOT PAY -- three lean strengths all came '
    'in at or below baseline. Do not spend this slot on it.\n'
    '  * STANDING DOWN the exposed side DOES: stop bidding when the DEX is rich beyond a '
    'threshold, stop offering when it is cheap. +0.20 to +0.27 net against a -0.57 '
    'baseline. At matched uptime a random gate scores -0.90 to -1.71 and a '
    'reversed-sign gate -0.27 to -0.84, so this is the signal and not just quoting less.\n'
    '  * It is ADDITIVE with a plain book-spread gate: spread>=7bp alone +0.52, basis '
    'alone +0.20, both +1.07 at +1.28 bp/fill.\n'
    '  * Honestly sized: split in half, those 14 days are opposite regimes. The gates cut '
    'the losing half\'s loss by 73% and are a wash on total net in the winning half. Edge '
    'PER FILL improves in both (-3.27 -> -1.42 bp, +2.73 -> +4.23 bp). It makes fills '
    'better; it does not make every regime profitable.\n\n'
    '`/opt/tools/basis_signal.py` has this as pure functions (`drift_bp`, `side_allowed`) '
    'that are safe to import and call from `quote()` -- no file reads, no network, and '
    'they replay identically. No threshold is baked in: `basis_standdown_bp` defaults to '
    '0 (off) and the threshold grid was non-monotone, so treat the numbers above as a '
    'direction to search, not constants to copy.\n\n'
)

_MAKER_SWEEP_BRIEF = (
    'ON TUNING CONFIG: use `sweep_maker_config` rather than a write_file/'
    'backtest_maker_strategy loop. It replays a whole grid of config values against the '
    'same recorded book and tape in ONE call and returns the ranked table. The last few '
    'revision cycles each spent 15-30 sequential tool calls hand-climbing one knob at a '
    'time, which is slower, adds ~4k tokens of context per step, and searches one '
    'dimension at a time so it cannot see an interaction. Sweep first, then write the '
    'winning config once.\n\n'
)


def _refine_prompt_maker(strategy_name, parent_name, strategy_path, parent_score,
                          leaderboard, price_line) -> str:
    """The maker domain's clone case. Parallel to _refine_prompt, minus the
    threshold-trader concepts (buy_below/sell_above) that have no maker meaning.

    The generic _refine_prompt ends with 'Any buy_below/sell_above you set must be
    anchored to the current price' -- wrong for a maker that has no buy/sell thresholds,
    only half_width_bp/quote_size_usd/inventory_skew_bp. The system prompt is already
    maker-specific (_build_maker_revision_system_prompt); this makes the user prompt
    match it.
    """
    parent_path = STRATEGIES_DIR / parent_name
    parent_config = _read_json(parent_path / 'config.json', {})
    parent_state = _read_json(parent_path / 'state.json', {})
    trade_tail = _tail_lines(TRADES_DIR / f'{parent_name}.log')
    clone_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}`. It has not started quoting yet.\n\n'
        f'{price_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s current state.json: {json.dumps(parent_state)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f"Parent `{parent_name}`'s most recent trades:\n{trade_tail}\n\n"
        f"The clone's main.py (identical to the parent's right now -- this is what you'd "
        f"edit to change quoting logic, not just config.json):\n```python\n{clone_main_py}\n```\n\n"
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running, including any you revised in previous cycles): {json.dumps(leaderboard)}\n\n'
        f'{_MAKER_BASIS_BRIEF}'
        f'Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), then commit your changes to a new git branch inside that directory. '
        f'The entry point is `quote(book, state, config)` -- test your revision with '
        f'`backtest_maker_strategy` and check that `decide_source` is '
        f'"main.py:quote" and `beats_null` is true before committing.\n\n'
        f'{_MAKER_SWEEP_BRIEF}'
    )


def _explore_prompt_maker(strategy_name, strategy_path, leaderboard, price_line) -> str:
    """The maker domain's template-spawn case. Parallel to _explore_prompt, but
    references quote()/backtest_maker_strategy/beats_null instead of
    decide()/backtest_strategy/beats_buy_hold, and maker config knobs instead
    of buy_below/sell_above.

    The generic _explore_prompt is written for the sdex threshold-trader domain
    and sends the model wrong instructions about the entry point, fitness tool,
    and config requirements. Found in the wild 2026-08-23: explore spawns on the
    maker domain were told to check decide_source "main.py:decide" and run
    backtest_strategy, neither of which exists for a maker strategy.
    """
    own_config = _read_json(strategy_path / 'config.json', {})
    own_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh, '
        f'unmodified checkout of /opt/template_repo_maker -- NOT a clone of any existing '
        f'strategy. It has no parent, no trade history and no track record, so there is '
        f'nothing here to improve on. Your job this time is EXPLORATION: give the '
        f'population a strategy that is structurally different from what it already '
        f'runs.\n\n'
        f'{price_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'Note the template ships inert (half_width_bp=0, quote_size_usd=0). monitor.py '
        f'checks the config you leave behind: `name` must still be exactly '
        f'"{strategy_name}", and the maker knobs (half_width_bp, quote_size_usd, '
        f'inventory_band_usd, inventory_skew_bp, refresh_interval_s) must be present and '
        f'in range. If you leave them at 0, monitor will seed them from the current '
        f'market -- but that is a mechanical default, not a revision. Even if your logic '
        f'does not use the standard knobs at all, you must still leave a config that '
        f'monitor can accept.\n\n'
        f'CONFIG.JSON IS YOURS TO EXTEND beyond those required keys -- the whole dict '
        f'reaches your `quote(book, state, config)` unchanged, in live trading and '
        f'backtest_maker_strategy alike. A new width rule, a volatility-adjusted floor, '
        f'a dynamic skew factor -- whatever your logic needs belongs in config.json under '
        f'a name that says what it means, not hardcoded in main.py. Two rules:\n'
        f'  * ALWAYS read your own keys as `config.get("your_key", <sensible '
        f'default>)`, never `config["your_key"]` -- a KeyError on the first tick fails '
        f'the smoke test and is reverted.\n'
        f'  * Do not rename, repurpose or drop `name`, `schema_version`, or the '
        f'standard maker knobs. Add alongside them.\n\n'
        f'Its main.py (the unmodified maker template -- a starting point, not a '
        f"parent's proven code, so you are free to restructure it, but keep main() and "
        f"its `if __name__ == '__main__':` guard):\n"
        f'```python\n{own_main_py}\n```\n\n'
        f'{_population_census()}\n\n'
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'Write something the census above shows the population is NOT already doing -- '
        f'a config-only nudge is a wasted slot here, since every unrevised template spawn '
        f'gets one for free. The unused signal modules named above are the concrete open '
        f'directions. Whatever you write, the entry point is `quote(book, state, config)` '
        f'-- a top-level `quote()` must remain importable (decide_source "main.py:quote", '
        f'not a fallback) and `beats_null` must come back true. Run '
        f'`backtest_maker_strategy` and iterate until it passes. Do NOT add a '
        f'`decide()` wrapper -- the entry point is `quote()`, not `decide()`.\n\n'
        f'{_MAKER_BASIS_BRIEF}'
        f'{_MAKER_SWEEP_BRIEF}'
        f'Commit your changes to a new git branch inside `{strategy_path}` when done.'
    )


def _refine_prompt_draftkings(strategy_name, parent_name, strategy_path, parent_score,
                             leaderboard, board_line) -> str:
    """The draftkings domain's clone case. Parallel to _refine_prompt_kalshi.

    Shows the parent's bet log rather than leaning on its state.json, for the reason
    _refine_prompt_yield gives: the log is what the parent was scored on. Here that log
    interleaves two kinds of row -- 'bet' rows the strategy wrote and 'settlement' rows
    dk_settle.py appended once a game finished -- and joining them is how the model sees
    which of its views actually paid.
    """
    parent_path = STRATEGIES_DIR / parent_name
    parent_config = _read_json(parent_path / 'config.json', {})
    parent_state = _read_json(parent_path / 'state.json', {})
    bet_tail = _tail_lines(TRADES_DIR / f'{parent_name}.log')
    clone_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}` (a git checkout of the strategy code). It has not placed a '
        f'bet yet.\n\n'
        f'{board_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s current state.json (its own bookkeeping, NOT what it "
        f"is scored on): {json.dumps(parent_state)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f"Parent `{parent_name}`'s most recent log lines -- a mix of 'bet' rows it wrote "
        f"and 'settlement' rows dk_settle.py appended once a game finished. Join them on "
        f"the bet id to see which views paid and which just paid the vig; this log IS "
        f"what the parent was scored on:\n{bet_tail}\n\n"
        f"The clone's main.py (identical to the parent's right now -- this is what you'd "
        f"edit to change the betting logic, not just config.json):\n"
        f"```python\n{clone_main_py}\n```\n\n"
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running, including any you revised in previous cycles): '
        f'{json.dumps(leaderboard)}\n\n'
        f'Scores near {_FACTS["starting_score"]:.0f} mean the strategy has not settled '
        f'enough bets to have separated from the null yet -- expect that for the first '
        f'few cycles after any change, since a bet struck this morning may not settle '
        f'until tonight. Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), run backtest_draftkings_strategy to check the change '
        f'before committing, and commit to a new git branch inside that directory.'
    )


def _explore_prompt_draftkings(strategy_name, strategy_path, leaderboard, board_line) -> str:
    """The draftkings domain's template-spawn case.

    Omits _population_census() for the same reason the null/forecast/kalshi/yield
    explore prompts do: that census is sdex-specific machinery built around a population
    with months of accumulated variety.

    Says outright that an empty team_bias bets nothing. That is not a detail here: the
    2026-08-23 cycle that spawned seed_f806607327be logged "0 trades over 45d <-- will
    never trade; it is starting sterile", which is exactly what the unmodified template
    does, and an explore slot that leaves it that way has spent the population's one
    structural-novelty slot on a strategy that cannot be measured at all.
    """
    own_config = _read_json(strategy_path / 'config.json', {})
    own_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh, '
        f'unmodified checkout of /opt/template_repo_draftkings -- NOT a clone of any '
        f'existing strategy. It has no parent, no bet history and no track record, so '
        f'there is nothing here to improve on. Your job this time is EXPLORATION: give '
        f'the population a strategy that picks games on a genuinely different basis from '
        f'what it already runs.\n\n'
        f'{board_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'monitor.py checks the config you leave behind: `name` must still be exactly '
        f'"{strategy_name}", and `edge_threshold`, `max_bets_per_day`, `home_bias`, '
        f'`underdog_bias`, `leagues` and `team_bias` must all be present and in range '
        f'(see the system prompt for the bounds). Even if your logic does not use a '
        f'plain edge threshold at all, leave those knobs in range -- otherwise monitor '
        f'repairs them back to safe defaults. A team_bias key naming a team that does '
        f'not exist is DELETED, not clamped, so do not invent abbreviations.\n\n'
        f'THE TEMPLATE AS SHIPPED BETS NOTHING. Its default rule fires only where '
        f'`team_bias` gives it a view, and team_bias starts empty -- so an unrevised '
        f'spawn places zero bets, backtests as 0 trades with no verdict, and can never '
        f'be scored. Leaving it that way wastes this slot. But a hand-written table of '
        f'team corrections is also a poor use of it: seed_config and inject_experiments '
        f'already plant mechanical team biases for free, so a revision whose only '
        f'content is a different list of teams has produced nothing the population would '
        f'not have had anyway.\n\n'
        f'The open direction is main.py. `decide(game, record, state, config)` is handed '
        f"this strategy's own settled history in `record` ('LEAGUE:TEAM' -> bets, wins, "
        f'pnl, edge) and does not have to use it as a static lookup: deriving a view '
        f'from realized edge per team, requiring a minimum settled sample before backing '
        f'anyone, reading the spread/total against the moneyline, or conditioning on '
        f'league or start time are all changes that can only be made in code. Put '
        f'whatever numbers that needs in config.json under names that say what they '
        f'mean, and read them with `config.get("key", <default>)`.\n\n'
        f'Its main.py (the unmodified template -- a starting point, not a parent\'s '
        f'proven code, so you are free to restructure it, but keep main(), its '
        f'`__main__` guard, the SIGTERM handler and the daily-window call into '
        f'dk_book):\n'
        f'```python\n{own_main_py}\n```\n\n'
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'Whatever you write, a top-level `decide()` must remain importable: run '
        f'backtest_draftkings_strategy and check decide_source is "main.py:decide" '
        f'before trusting any of its other numbers, and check that `trades` is above '
        f'zero -- a strategy that never bets is not a cautious strategy here, it is an '
        f'unmeasurable one. beats_null being false is not automatically a failure (the '
        f'vig means the average bettor cannot clear it), but an importable decide() that '
        f'actually places bets is not optional.\n\n'
        f'Commit your changes to a new git branch inside `{strategy_path}` when done.'
    )


def _refine_prompt_dknfl(strategy_name, parent_name, strategy_path, parent_score,
                         leaderboard, board_line) -> str:
    """The dknfl domain's clone case. Shows the parent's scored record (what it was ranked
    on) rather than its state.json."""
    parent_path = STRATEGIES_DIR / parent_name
    parent_config = _read_json(parent_path / 'config.json', {})
    record = []
    try:
        import dknfl_book
        record = [{k: r[k] for k in ('label', 'points', 'pct', 'source', 'optimal')}
                  for r in dknfl_book.scored(parent_name)][-8:]
    except Exception:
        pass
    clone_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'A new clone `{strategy_name}` of `{parent_name}` was just created at '
        f'`{strategy_path}` (a git checkout of the strategy code). It has not built a '
        f'lineup yet.\n\n'
        f'{board_line}'
        f"Parent `{parent_name}`'s config.json: {json.dumps(parent_config)}\n"
        f"Parent `{parent_name}`'s score this cycle: {parent_score}\n"
        f"Parent `{parent_name}`'s most recent scored slates (points, percentile in the "
        f"field, whether that field was real or modeled, and the slate's hindsight-"
        f"optimal score) -- this IS what the parent was ranked on: {json.dumps(record)}\n\n"
        f"The clone's main.py (identical to the parent's right now -- this is what you'd "
        f"edit to change how lineups are built, not just config.json):\n"
        f"```python\n{clone_main_py}\n```\n\n"
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'Scores near {_FACTS["starting_score"]:.0f} mean too few slates have been scored '
        f'to separate from the null -- expect that for a week or more after any change. '
        f'Revise the clone at `{strategy_path}` so that it beats its '
        f'parent\'s score (see THE GOAL below), run backtest_dknfl_strategy to check the change before committing, and '
        f'commit to a new git branch inside that directory.'
    )


def _explore_prompt_dknfl(strategy_name, strategy_path, leaderboard, board_line) -> str:
    """The dknfl domain's template-spawn case."""
    own_config = _read_json(strategy_path / 'config.json', {})
    own_main_py = _read_text(strategy_path / 'main.py')
    return (
        f'`{strategy_name}` was just created at `{strategy_path}`. It is a fresh, '
        f'unmodified checkout of /opt/template_repo_dknfl -- NOT a clone of any existing '
        f'strategy. It has no parent and no track record. Your job this time is '
        f'EXPLORATION: give the population a strategy that builds lineups on a genuinely '
        f'different basis from what it already runs.\n\n'
        f'{board_line}'
        f'Its config.json right now: {json.dumps(own_config)}\n'
        f'monitor.py checks the config you leave behind: `name` must still be exactly '
        f'"{strategy_name}", and every knob listed in the system prompt must be present '
        f'and in range. Even if your logic ignores some of them, leave them in range -- '
        f'otherwise monitor repairs them back to defaults.\n\n'
        f'A knob-only change is the weakest thing this slot can produce: seed_config and '
        f'inject_experiments already draw fresh knob settings for every unrevised spawn. '
        f'The open direction is main.py -- a different projection, a different lineup '
        f'construction (game stacks, salary-lag value, ceiling from best games, '
        f'contrarian fades of the most obvious plays), or a decide() that learns from '
        f'`record` which of its own choices paid.\n\n'
        f'Its main.py (the unmodified template -- a starting point, so you are free to '
        f'restructure it, but keep main(), its `__main__` guard and the build-window call '
        f'into dknfl_book):\n'
        f'```python\n{own_main_py}\n```\n\n'
        f'Current leaderboard (strategy name -> score, all strategies currently '
        f'running): {json.dumps(leaderboard)}\n\n'
        f'Whatever you write, a top-level `decide()` must remain importable: run '
        f'backtest_dknfl_strategy and check decide_source is "main.py:decide" and '
        f'`invalid` is 0 before trusting any of its other numbers. Commit your changes to '
        f'a new git branch inside `{strategy_path}` when done.'
    )

# What the model replies to an in-place revision it could not improve on. Newcomers do not get
# this way out: the loop needs them to differ from their parents.


def _head_commit(strategy_path) -> str:
    r = subprocess.run(['git', '-c', f'safe.directory={strategy_path}', '-C', str(strategy_path),
                        'rev-parse', '--short', 'HEAD'], capture_output=True, text=True)
    return r.stdout.strip() or 'HEAD'


def _inplace_prompt(strategy_name, strategy_path, score, leaderboard, obs_line) -> str:
    """The operator's in-place revision (`once.sh --strategy`), for every domain.

    One prompt rather than one per domain: the system prompt already carries the game, and
    what differs here is only the situation -- this is not a newcomer, it has a record.
    """
    sources = ''.join(
        f'Its {p.name}:\n```python\n{_read_text(p)}\n```\n\n'
        for p in sorted(strategy_path.glob('*.py')))
    extra = _numerai_parent_lines(strategy_name) if _DOMAIN.NAME == 'numerai' else ''
    evidence = _REFINE_EVIDENCE.get(_DOMAIN.NAME, _REFINE_EVIDENCE_DEFAULT)
    head = _head_commit(strategy_path)
    return (
        f'This is an IN-PLACE revision of `{strategy_name}` at `{strategy_path}`, requested '
        f'by the operator. It is neither of the two jobs described above: it is not a new '
        f'clone and not a template spawn. It is an existing strategy with a record, stopped '
        f'while you work and restarted under the same name when you finish. There is no '
        f'separate parent: wherever "the parent" is mentioned, it means this strategy as it '
        f'stands now, before your changes.\n\n'
        f'{obs_line}'
        f'Its config.json: {json.dumps(_read_json(strategy_path / "config.json", {}))}\n'
        f'Its state.json: {json.dumps(_read_json(strategy_path / "state.json", {}))}\n'
        f'Its score: {score}\n'
        f'{extra}'
        f'Its most recent activity:\n{_tail_lines(TRADES_DIR / f"{strategy_name}.log")}\n\n'
        f'{sources}'
        f'Current leaderboard (strategy name -> score): {json.dumps(leaderboard)}\n\n'
        f'THE GOAL. Make this strategy score higher than it does now. Change what it '
        f'decides: refactoring, speed-ups and error handling do not count as the '
        f'improvement. Before committing, {evidence}, and give both results in your final '
        f'message.\n\n'
        f'THE BASELINE is the code as it is right now, commit {head}, run with its current '
        f'config.json. Measure that code itself (import it, or `git -C {strategy_path} show '
        f'{head}:main.py`), never a rule described in its comments, its config.json or an '
        f'earlier commit message: those can describe an older version.\n\n'
        f'IF NOTHING BEATS THE BASELINE, that is a good answer. Do not make a change for the '
        f'sake of making one. Leave the directory exactly as you found it, commit nothing, '
        f'and reply with a line reading {NO_IMPROVEMENT} followed by what you tried. The '
        f'current version is then kept and restarted. This overrides anything above that '
        f'says every revision has to change a file. A change that leaves every decision the '
        f'same is rejected.\n\n'
        f'RULES FOR AN IN-PLACE REVISION. Do not edit or delete state.json: it is put back '
        f'exactly as it was before the restart, so your code must run correctly from the '
        f'state.json shown above. Keep `name` in config.json unchanged. Do not start or stop '
        f'the strategy yourself. If your revision fails its checks, the current version is '
        f'restored and restarted.\n\n'
        f'Commit your changes to a new git branch inside `{strategy_path}` when done.'
    )


def _require_known_model() -> None:
    """An unknown nickname falls back to gpt silently. The loop lives with that; an operator
    who named a model for one revision must not get a different one."""
    nick = os.environ.get('MASTER_AGENT_MODEL', 'gpt')
    if nick not in MODEL_NICKNAMES:
        sys.exit(f'unknown MASTER_AGENT_MODEL {nick!r}; known: {", ".join(sorted(MODEL_NICKNAMES))}')


def _compose_revision_messages(strategy_name: str, parent_name: str, parent_score: str,
                                leaderboard_json: str, observation: str, role: str):
    """Build the exact messages a revision turn would open with, no model call.

    Shared by `revise_strategy` (which sends this to `run_turn`) and
    `dump_revision_prompt` (which writes it to a file for a human to carry out via
    Claude Code instead) -- both must ask for identically the same revision.

    `role` picks the user prompt: `refine` for a clone of a leader (parent config, state,
    trade tail and score -- beat its score), `explore` for a fresh template spawn (a
    census of what the population already runs, and an instruction to differ).

    `observation` is whatever the domain knew at the top of the cycle, encoded as one argv
    token by monitor.py (see domain.py). For sdex that is still literally `str(price)`, so
    a hand-typed `... <score> <leaderboard> 0.1666` keeps working exactly as before; an
    empty string means monitor could not observe anything this cycle, which the prompt has
    a branch for. Decoding is the domain's job so a domain with a structured observation
    needs no change to this argv contract.

    Returns `(messages, resolved_role, strategy_path)`.
    """
    strategy_path = STRATEGIES_DIR / strategy_name
    if role not in (ROLE_REFINE, ROLE_EXPLORE, ROLE_INPLACE):
        role = ROLE_REFINE
    if parent_name == strategy_name and role != ROLE_INPLACE:
        # Structural, and deliberately independent of what monitor passed: a strategy
        # that is its own parent is exactly the template-spawn case, and it is the one
        # the refine prompt degenerates on. This holds even if a future caller forgets
        # the role argument entirely.
        role = ROLE_EXPLORE

    try:
        leaderboard = json.loads(leaderboard_json)
    except Exception:
        leaderboard = {}

    # How the observation is stated to the model is the domain's wording: for sdex it is
    # the "this is ground truth, not a historical price" framing that stops the model
    # anchoring on a price out of its training data.
    price_line = _DOMAIN.observation_line(_DOMAIN.decode_observation(observation))

    if role == ROLE_INPLACE:
        # A fresh conversation, not _load_revision_history: that file is the tail of
        # whatever revision last touched this directory, cut to a few messages.
        prompt = _inplace_prompt(strategy_name, strategy_path, parent_score, leaderboard,
                                 price_line)
        return ([{'role': 'system', 'content': REVISION_SYSTEM_PROMPT},
                 {'role': 'user', 'content': prompt}], role, strategy_path)

    if _DOMAIN.NAME == 'null':
        if role == ROLE_EXPLORE:
            prompt = _explore_prompt_null(strategy_name, strategy_path, leaderboard,
                                          price_line)
        else:
            prompt = _refine_prompt_null(strategy_name, parent_name, strategy_path,
                                         parent_score, leaderboard, price_line)
    elif _DOMAIN.NAME == 'numerai':
        if role == ROLE_EXPLORE:
            prompt = _explore_prompt_numerai(strategy_name, strategy_path, leaderboard,
                                             price_line)
        else:
            prompt = _refine_prompt_numerai(strategy_name, parent_name, strategy_path,
                                            parent_score, leaderboard, price_line)
    elif _DOMAIN.NAME == 'forecast':
        if role == ROLE_EXPLORE:
            prompt = _explore_prompt_forecast(strategy_name, strategy_path, leaderboard,
                                              price_line)
        else:
            prompt = _refine_prompt_forecast(strategy_name, parent_name, strategy_path,
                                             parent_score, leaderboard, price_line)
    elif _DOMAIN.NAME == 'kalshi':
        if role == ROLE_EXPLORE:
            prompt = _explore_prompt_kalshi(strategy_name, strategy_path, leaderboard,
                                            price_line)
        else:
            prompt = _refine_prompt_kalshi(strategy_name, parent_name, strategy_path,
                                           parent_score, leaderboard, price_line)
    elif _DOMAIN.NAME == 'yield':
        if role == ROLE_EXPLORE:
            prompt = _explore_prompt_yield(strategy_name, strategy_path, leaderboard,
                                           price_line)
        else:
            prompt = _refine_prompt_yield(strategy_name, parent_name, strategy_path,
                                          parent_score, leaderboard, price_line)
    elif _DOMAIN.NAME == 'sdex_maker':
        if role == ROLE_EXPLORE:
            prompt = _explore_prompt_maker(strategy_name, strategy_path, leaderboard,
                                           price_line)
        else:
            prompt = _refine_prompt_maker(strategy_name, parent_name, strategy_path,
                                          parent_score, leaderboard, price_line)
    elif _DOMAIN.NAME == 'draftkings':
        if role == ROLE_EXPLORE:
            prompt = _explore_prompt_draftkings(strategy_name, strategy_path, leaderboard,
                                                price_line)
        else:
            prompt = _refine_prompt_draftkings(strategy_name, parent_name, strategy_path,
                                               parent_score, leaderboard, price_line)
    elif _DOMAIN.NAME == 'dknfl':
        if role == ROLE_EXPLORE:
            prompt = _explore_prompt_dknfl(strategy_name, strategy_path, leaderboard,
                                           price_line)
        else:
            prompt = _refine_prompt_dknfl(strategy_name, parent_name, strategy_path,
                                          parent_score, leaderboard, price_line)
    elif role == ROLE_EXPLORE:
        prompt = _explore_prompt(strategy_name, strategy_path, leaderboard, price_line)
    else:
        prompt = _refine_prompt(strategy_name, parent_name, strategy_path, parent_score,
                                leaderboard, price_line)

    if role == ROLE_REFINE:
        prompt = prompt.rstrip() + '\n\n' + _refine_goal(parent_name, parent_score,
                                                         leaderboard)

    messages = _load_revision_history(strategy_path)
    messages.append({'role': 'user', 'content': prompt})
    return messages, role, strategy_path


def revise_strategy(strategy_name: str, parent_name: str, parent_score: str = '',
                     leaderboard_json: str = '{}', observation: str = '',
                     role: str = ROLE_REFINE, prompt_path: str = '') -> None:
    """One-shot entry point invoked by monitor.py's provisioning stage.

    Hands a freshly-created, not-yet-started strategy directory to the LLM with full
    tool access so it can rewrite config/code and commit the revision itself, instead
    of monitor.py applying a fixed random tweak.

    `role` is a trailing positional rather than a flag because __main__ below is a bare
    `revise_strategy(*sys.argv[2:])` splat, so a defaulted positional keeps a hand-typed
    five-argument invocation working with no change there.

    `prompt_path` (in-place revisions) is a prompt_file.py file, possibly edited by the
    operator, sent instead of the composed prompt.
    """
    messages, role, strategy_path = _compose_revision_messages(
        strategy_name, parent_name, parent_score, leaderboard_json, observation, role)
    if role == ROLE_INPLACE:
        _require_known_model()
    if prompt_path:
        system, task = prompt_file.read(prompt_path)
        messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': task}]
    print(f'[revise-strategy] {strategy_name} role={role}')
    # The transcript is the only record of which model did a revision. The nickname is
    # printed beside the resolved name because an unknown one falls back to gpt silently.
    print(f'[revise-strategy] model={MODEL} '
          f'(MASTER_AGENT_MODEL={os.environ.get("MASTER_AGENT_MODEL", "<unset>")})')
    _start_charged_revision()

    # The retry loop. `before` is captured once, outside: the question at every attempt is
    # "has anything changed since the clone was handed to me", not "since the last turn",
    # so a model that writes a file on attempt 2 and nothing on attempt 3 still counts as
    # having revised.
    before = _repo_fingerprint(strategy_path)
    main_py_before = _main_py_digest(strategy_path)
    # Read now, before the model can move HEAD: this is the commit monitor.py captured as
    # `before_head` immediately before starting this subprocess, so it is the same
    # baseline monitor will judge replayability against. Read after the first write and
    # it would be the candidate's own commit, and check_replayable would compare the file
    # to itself.
    baseline_main_py = _main_py_at(strategy_path, 'HEAD')
    nudged_for_config_only = False
    reply = ''
    for attempt in range(1, REVISION_MAX_ATTEMPTS + 1):
        reply = run_turn(messages)
        print(reply)
        if reply.startswith('[error:'):
            break       # the model is unreachable; another attempt buys nothing

        after = _repo_fingerprint(strategy_path)
        wrote_nothing = (before is not None and after is not None and after == before)
        # An explore spawn that only moved numbers has spent the one slot the population
        # has for structural novelty on something the unrevised fallback produces for
        # free. Across the emperor cycles logged to 2026-08-05, all 9 write_file calls in
        # 17 revisions went to config.json and not one revision ever edited main.py --
        # which is what a population of 141 main.py files with ~10 distinct hashes,
        # 113 of them covered by the top three, is made of.
        #
        # Explore only. For a refine slot a config-only change is a legitimate answer:
        # improving on a parent's thresholds is exactly what that role was asked for.
        config_only = (role == ROLE_EXPLORE
                       and not wrote_nothing
                       and main_py_before is not None
                       and _main_py_digest(strategy_path) == main_py_before)

        # A real answer: the operator keeps the version they have. From a newcomer too, where
        # monitor.py measures the improvement and would reject a change made to have one.
        if (wrote_nothing and NO_IMPROVEMENT in reply
                and (role == ROLE_INPLACE or callable(getattr(_DOMAIN, 'improvement', None)))):
            break
        if not wrote_nothing and not config_only:
            break       # it wrote something structural, or git cannot tell us -- done
        if attempt == REVISION_MAX_ATTEMPTS:
            if wrote_nothing:
                print(f'[revise-strategy] {strategy_name} still modified nothing after '
                      f'{REVISION_MAX_ATTEMPTS} attempts; leaving it to monitor.py')
            break
        if wrote_nothing:
            print(f'[revise-strategy] {strategy_name} modified no files on attempt '
                  f'{attempt}; sending it back to actually write the changes it described')
            messages.append({'role': 'user', 'content': _no_op_correction(strategy_path)})
            continue
        # Nudged at most once, and never escalated into a rejection. Unlike a no-op, a
        # config-only revision is a real answer -- it is just the weak one, and the model
        # is explicitly offered the option of standing by it. Pressing harder than this
        # would buy main.py churn for its own sake, which is not what the slot is for
        # either.
        if nudged_for_config_only:
            break
        nudged_for_config_only = True
        print(f'[revise-strategy] {strategy_name} ({role}) changed config.json only on '
              f'attempt {attempt}; asking once for a main.py change instead')
        messages.append({'role': 'user', 'content': _config_only_correction(strategy_path)})

    # One extra turn, outside the loop above and bounded to exactly one, for a main.py
    # that would be reverted for a top-level statement. Outside rather than folded into
    # the loop because it is a different question: that loop asks whether the model did
    # any work, this asks whether the work it did will survive monitor.py's gate. Bounded
    # to one because a model that cannot move a line into a function after being shown the
    # rule will not manage it on a third ask either, and the mechanical fallback is not a
    # catastrophe -- a wasted revision plus an unbounded prompt loop would be.
    if not reply.startswith('[error:'):
        fault = _replayability_fault(strategy_path, strategy_name, baseline_main_py)
        if fault:
            print(f'[revise-strategy] {strategy_name} wrote a main.py that would be '
                  f'reverted ({fault}); asking once for it to be moved into a function')
            messages.append({'role': 'user',
                             'content': _replayability_correction(fault)})
            reply = run_turn(messages)
            print(reply)
            still = _replayability_fault(strategy_path, strategy_name, baseline_main_py)
            if still:
                print(f'[revise-strategy] {strategy_name} main.py still not importable '
                      f'({still}); leaving it to monitor.py')

    _save_revision_history(strategy_path, messages)
    if reply.startswith('[error:'):
        # run_turn gave up (quota exhausted, or server errors past the retry budget)
        # rather than actually revising anything. Exit non-zero so monitor.py's caller
        # applies its random-tweak fallback -- without this the clone would silently
        # start as a byte-identical copy of its parent.
        print(reply, file=sys.stderr)  # monitor.py logs stderr for a failed revision
        sys.exit(1)


# Sentinel monitor.py's REVISION_MODE=manual polls for -- see dump_revision_prompt /
# revision_done below and monitor.py's matching MANUAL_REVISION_DONE_FILE. Keep both
# files in sync if either path changes.
MANUAL_REVISION_DONE_FILE = Path('/opt/run/.revision_done')
DEFAULT_REVISION_PROMPT_FILE = Path('/opt/run/pending_revision.md')


def dump_revision_prompt(strategy_name: str, parent_name: str, parent_score: str = '',
                          leaderboard_json: str = '{}', observation: str = '',
                          role: str = ROLE_REFINE, out_path: str = '') -> None:
    """Write the revision prompt to a file instead of sending it to the model.

    For monitor.py's REVISION_MODE=manual: the same prompt `revise_strategy` would open
    a run_turn loop with, dumped so a human can paste it into Claude Code and carry out
    the revision by hand under direct supervision -- see `_compose_revision_messages`,
    which both share so a manual revision is asked exactly what an automatic one would
    be. Never calls the model and never touches `.strategy-revision-history.json`.
    """
    messages, role, strategy_path = _compose_revision_messages(
        strategy_name, parent_name, parent_score, leaderboard_json, observation, role)
    print(f'[dump-revision-prompt] {strategy_name} role={role}')

    out = Path(out_path) if out_path else DEFAULT_REVISION_PROMPT_FILE
    if role == ROLE_INPLACE:        # goes back to the model through prompt_file.read
        _require_known_model()
        ok, line = revision_budget.check(MODEL)     # refuse before anything is stopped
        if not ok:
            sys.exit(line)
        print(f'budget: {line}')
        prompt_file.write(out, messages[0]['content'], messages[1]['content'])
        print(f'model: {MODEL}')
        return
    parts = [
        f'# Manual revision for `{strategy_name}` (role={role})\n',
        f'All edits must be made under this exact absolute path -- use it for every '
        f'read/write regardless of your own current working directory:\n\n'
        f'    {strategy_path}\n',
    ]
    for m in messages:
        label = {'system': 'SYSTEM', 'user': 'TASK'}.get(m['role'], m['role'].upper())
        parts.append(f'\n---\n## {label}\n\n{m["content"]}\n')
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('\n'.join(parts))
    print(f'Wrote revision prompt for {strategy_name} to {out}')


def revision_done(strategy_name: str = '') -> None:
    """Touch the sentinel monitor.py's manual-revision wait polls for.

    Not a hard gate -- touching this early or by mistake costs at most one wasted
    revision slot, since `revision_changed_anything` back in monitor.py still checks
    the working tree independently before anything is committed, exactly as it does for
    a no-op model reply today.
    """
    loop_user.prepare()     # a by-hand revision edits as root; the loop must own the result
    MANUAL_REVISION_DONE_FILE.touch()
    label = f' for {strategy_name}' if strategy_name else ''
    print(f'Marked the manual revision{label} done ({MANUAL_REVISION_DONE_FILE}); '
          f'monitor.py will resume at its next poll.')


def main():
    messages = [{
          'role': 'system',
          'content': (
              'You are a monitoring agent.  Your job is to monitor the trading bots '
              'that are successful, and update the strategies to optimize income. '
              'You can use any tool at your disposal, including fetching information '
              'from the internet to predict price movement.  You may update yourself '
              'as well.'
          )
    }]
    print("Agent ready. Type 'exit' to quit.")
    while True:
        try:
            user_input = input('> ')
        except EOFError:
            # stdin closed (piped input exhausted, or Ctrl-D) -- exit like 'exit'
            print()
            break
        except KeyboardInterrupt:
            print()
            break
        if not user_input.strip():
            continue
        if user_input.strip().lower() in ('exit', 'quit'):
            break
        if _handle_model_command(user_input):
            continue
        messages.append({'role': 'user', 'content': user_input})
        reply = run_turn(messages)
        print(reply)


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'revise-strategy':
        revise_strategy(*sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == 'retry-after-smoke-failure':
        retry_after_smoke_failure(*sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == 'dump-revision-prompt':
        dump_revision_prompt(*sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == 'revision-done':
        revision_done(*sys.argv[2:])
    else:
        main()

#!/usr/bin/env python3
"""The Numerai Classic tournament domain -- STEP 1 STUB. See NUMERAI.md.

WHAT THIS IS TODAY
==================
A contract-conformant placeholder that exists so `./create.sh numerai` can bootstrap a
container (create.sh refuses a domain with no module and no template repo) in which
NUMERAI.md's Phase 0 -- download the data, build the cache, time a baseline fit -- can
run against the real image, the real venv and the real disk.

It deliberately cannot run the loop. `observe()` always returns None, so monitor.py
prints OBSERVE_FAILURE_NOTE and sleeps every cycle: no bootstrap spawns, no clones, no
revision calls, no credits spent on the revision model. That is the honest answer while
there is no judge: the scoring engine (tools/numerai_engine.py) and the evaluator daemon
do not exist yet, and a population ranked on nothing would be culled on tiebreaks and
revised against an sdex-flavoured prompt (master-agent.py has no numerai prompt yet).

Every other member is the money-free answer domain_null/domain_forecast give, and none
of them is ever reached while observe() is None. Phase 1 replaces observe(), score(),
score_path(), replay(), the config members and the reports; the live members stay
closed until Phase 2 (submissions, no-stake API key).

THE GAME, WHEN IT EXISTS
========================
A strategy's genome is model.py -- `fit(X, y, eras, config)` and `predict(model, X,
eras)` -- plus config.json. A single evaluator (not the strategy) trains it on TRAIN
eras and scores it on held-out SELECT eras by per-era BMC against Numerai's published
benchmark; a sealed HOLDOUT split is scored only at promotion. Score is a property of
the genome hash, not of elapsed time. See NUMERAI.md "Design problem 1/2".

Select it with DOMAIN=numerai.
"""
import json
import os
from dataclasses import dataclass
from pathlib import Path

import domain

NAME = 'numerai'

# Overridable for the same reason domain_forecast's is: selftest and scratch runs. Read by
# create.sh out of this file's source with a regex, so keep the literal on this line.
TEMPLATE_REPO = os.environ.get('NUMERAI_TEMPLATE_REPO', 'file:///opt/template_repo_numerai')

STARTING_SCORE = 1000.0

# Where the engine will keep the int8 data cache and the per-genome score cache: in /opt
# but outside every watched repo (/opt/master_agent, /opt/tools) and every strategy
# directory, like /opt/stable/. Nothing reads it yet; named here so Phase 0's spike and
# Phase 1's engine agree on one place.
DATA_DIR = Path(os.environ.get('NUMERAI_DATA_DIR', '/opt/numerai_data'))

# Placeholder. In Phase 1 this is sized from the evaluator's measured time per genome and
# the expected queue depth -- a strategy waiting for its first evaluation sits at
# STARTING_SCORE with no evidence, and must not be rank-culled for that. Kept at the
# value every domain shared before RANK_GRACE_S became domain-owned until there is a
# measurement to replace it with.
RANK_GRACE_S = 3 * 3600

# No money exists in this domain until Phase 3 (staking), and Phase 2's submissions go
# through tools/ behind live_enabled()/can_execute_live(), never through a smoke run.
SMOKE_ENV = {}

OBSERVE_FAILURE_NOTE = ('numerai domain is a step-1 stub: no scoring engine yet '
                        '(NUMERAI.md Phase 1), so the loop is idling on purpose')

REPLAY_DAYS = 1
REPLAY_WINDOW = 'held-out Numerai validation eras (not implemented yet)'


@dataclass
class Observation:
    """Which data version and round the engine is on. Unused until Phase 1."""
    data_version: str = 'v5.3'
    round_number: int = 0


def observe():
    """Always None: see the module docstring. This is the switch that keeps the loop
    idle until the engine exists -- replacing it is Phase 1's first change, not a fix."""
    return None


def observe_population(obs, state):
    return obs


def encode_observation(obs):
    return json.dumps({'data_version': obs.data_version, 'round_number': obs.round_number})


def decode_observation(text):
    if not text:
        return None
    try:
        data = json.loads(text)
        return Observation(data_version=str(data['data_version']),
                           round_number=int(data['round_number']))
    except Exception:
        return None


def observation_line(obs):
    if obs is None:
        return 'No observation for this cycle.\n'
    return (f'Numerai data version {obs.data_version}, round {obs.round_number}. '
            f'There is no price in this domain.\n')


def score(state_dict, obs):
    """No judge yet, so nothing a strategy wrote can be believed. STARTING_SCORE for
    everyone, and say so."""
    return STARTING_SCORE, ['numerai engine not built']


def score_path(strategy_path, obs):
    return None


def activity_log_path(name):
    return domain.TRADES_DIR / f'{name}.log'


def activity(name):
    return 0, 0.0, 0.0


def config_signature(state_entry):
    """Phase 1: the genome hash (model.py + config.json). Unscored until then."""
    return None


def replay(strategy_dir):
    return None


def importability(source_or_path):
    return None


def live_enabled():
    return False, 'numerai domain is a stub: submissions are Phase 2 (NUMERAI.md)'


def caps():
    return None


def can_execute_live(name):
    return False, 'numerai domain is a stub: submissions are Phase 2 (NUMERAI.md)'


def promotion_sizing(name):
    return None


def prepare_live(name):
    return {}


def retire_live(old_name):
    return True, []


def normalize_config(cfg_path, name):
    try:
        cfg = json.load(open(cfg_path))
    except Exception:
        return False
    if not isinstance(cfg, dict) or cfg.get('name') == name:
        return False
    cfg['name'] = name
    json.dump(cfg, open(cfg_path, 'w'), indent=2)
    return True


def sanitize_config(cfg_path, obs=None):
    return []


def repair_config(cfg_path, name, obs):
    return []


def config_is_sane(cfg, name, obs):
    return isinstance(cfg.get('name'), str) and cfg['name'] == name


def inject_experiments(cfg_path, obs):
    return False


def seed_config(cfg_path, name, obs):
    normalize_config(cfg_path, name)


def tweak_config(parent_cfg_path, new_cfg_path, new_name):
    try:
        cfg = json.load(open(parent_cfg_path))
    except Exception as e:
        print(f'  could not read parent config {parent_cfg_path}: {e}')
        return False
    if not isinstance(cfg, dict):
        return False
    cfg['name'] = new_name
    json.dump(cfg, open(new_cfg_path, 'w'), indent=2)
    return True


def check_replayable(source, baseline_source, name):
    return None


def prepare_smoke_config(cfg, obs):
    return cfg


def check_smoke_state(raw, cfg, obs):
    return True, 'numerai stub: nothing to check'


def cleanup_scratch(scratch_name):
    activity_log_path(scratch_name).unlink(missing_ok=True)


def report_activity(performances, limit=None):
    pass


def stuck_report(performances, state, obs):
    return None


def report_regime(obs):
    pass


def report_experiments():
    pass


def report_live(live_name):
    pass


def ensure_background_jobs():
    pass


def background_jobs_alive():
    return True


def prompt_facts():
    return {'starting_score': STARTING_SCORE,
            'null_baseline': "Numerai's published benchmark model (BMC = 0)"}

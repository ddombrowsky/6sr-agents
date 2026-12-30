#!/bin/bash
#
# Create a container AND the /opt volume it runs against, for one domain, ready to start.
#
#     ./create.sh [--reuse-volume] [--model <nick>] [<domain>]   # domain defaults to sdex
#     docker start $(cat .containername)
#
#     <domain> may also be `stable` or `aqua_lp`, the two standalone live bots (7b).
#
# Those two lines are the whole contract. Everything the running system needs -- the
# populated v/ tree, the venv with `ollama` in it, the three git repos, env.sh with the
# API key and the DOMAIN selection -- is built here, so that `docker start` brings up a
# system that works on its first cycle instead of one that has to be hand-finished.
#
# Why any of this is necessary: /opt is a bind mount of v/, which is gitignored, so a new
# worktree starts with NO volume at all. The pieces below are exactly the ones that used
# to live only inside the one container nobody had ever recreated:
#
#   * /opt/agents/venv -- emperor.sh probes for an interpreter that can `import ollama`
#     and falls back to /usr/bin/python3, which cannot. Without the venv the whole LLM
#     layer is silently off and the logs look like ordinary cycles.
#   * /opt/master_agent and /opt/tools as git repos -- monitor.py's
#     check_boundary_integrity() halts live trading on a dirty or non-repo watched dir,
#     and emperor.sh commits its own self-revisions into them.
#   * the template repos as git repos -- every spawn is
#     `git clone file:///opt/template_repo...`, so without a commit in the domain's own
#     template the population cannot grow at all. All of the deployed templates are
#     inited, not just that one: /opt/st.sh walks `template_repo*` and the others would
#     each print a `not a git repository` fatal, and switching DOMAIN in v/env.sh would
#     otherwise land on a template that cannot be cloned.
#   * /opt/env.sh -- emperor.sh does `. ./env.sh` before anything else, and copy.sh
#     deliberately does NOT deploy it (it holds the key, and it is where DOMAIN and the
#     domain's cadence are set).
#
# The container is created STOPPED. It is brought up once, with the emperor kill switch
# (/opt/emperor.sh.UNMANAGED) already in place so supervisor's emperor sits inert, only
# so the venv can be built by the container's own interpreter -- building it on the host
# would pin the host's Python, not the image's. Then it is stopped.
#
# The switch STAYS. The emperor's loop revises this system's own code, unreviewed and with
# no spending cap, so no container starts it by default. Cycles are run with once.sh or the
# web UI. Deleting v/emperor.sh.UNMANAGED turns the emperor on.
#
# this relies on this file being in the image:
#
# /etc/supervisor/conf.d/emperor.conf
#
# [program:emperor]
# command=/opt/master_agent/emperor.sh
# directory=/opt/master_agent
# environment=MASTER_AGENT_MODEL=gpt,CYCLE_SLEEP=28800
# autostart=true
# autorestart=true
# startsecs=1
# stdout_logfile=/dev/fd/1
# stdout_logfile_maxbytes=0
# stderr_logfile=/dev/fd/2
# stderr_logfile_maxbytes=0
# stopsignal=TERM
# stopasgroup=true
# killasgroup=true
#
# NOTE the single environment= line. supervisord's ini parser keeps only the LAST
# occurrence of a duplicated key, so two environment= lines silently discard the first
# one -- which is how MASTER_AGENT_MODEL came to be absent from the running emperor's
# environment while the config appeared to set it. Add variables to that one line,
# comma-separated; never as a second line.
#
# killasgroup does NOT reach monitor.py: emperor.sh launches it under setsid, in its own
# session, deliberately (see the comment at that call). Restarting this program therefore
# leaves an orphaned monitor.py holding /opt/run/.monitor.lock, so stop the program, kill any
# surviving /opt/monitor.py, and only then start it again.

# -n flag = nodaemon, required to exist as init proc
#
# The `environment=` line is where a container's MASTER_AGENT_MODEL comes from, and
# CYCLE_SLEEP too unless the domain overrides it. Worth knowing before wondering why a
# fresh container sleeps 8h between cycles when monitor.py's own default is 3600: override
# per-run with `docker exec -e CYCLE_SLEEP=... `, or rebuild the image to change it for
# good.
#
# The per-domain route is a PACING dict in the domain module (domain.py's group 8), which
# this script appends to v/env.sh as `export` lines. env.sh is sourced by emperor.sh
# BEFORE it reads EMPEROR_RUN_HOURS or launches monitor.py, so those exports beat the
# supervisor line for both processes -- which is how `./create.sh null` gets a 2-minute
# monitor cycle and a 5-minute emperor window out of an image built for 8h and 12h.

set -e

CONTAINERNAME=.containername
IMAGE=${AGENT_IMAGE:-agenttest:latest}
REPO=$(cd "$(dirname "$0")" && pwd)

usage() {
    sed -n '3,6p' "$0" | sed 's/^# \{0,1\}//'
}

# ------------------------------------------------------------------- arguments
DOMAIN_NAME=
REUSE_VOLUME=0
MODEL_NICK=
EXPECT_MODEL=0
for arg in "$@" ; do
    if [ "$EXPECT_MODEL" -eq 1 ] ; then
        MODEL_NICK=$arg
        EXPECT_MODEL=0
        continue
    fi
    case "$arg" in
        --reuse-volume) REUSE_VOLUME=1 ;;
        --model) EXPECT_MODEL=1 ;;
        --model=*) MODEL_NICK=${arg#--model=} ;;
        -h|--help) usage ; exit 0 ;;
        -*) echo "ERROR: unknown flag $arg" >&2 ; usage >&2 ; exit 1 ;;
        *)
            if [ -n "$DOMAIN_NAME" ] ; then
                echo "ERROR: more than one domain given ($DOMAIN_NAME, $arg)" >&2
                exit 1
            fi
            DOMAIN_NAME=$arg
            ;;
    esac
done
if [ "$EXPECT_MODEL" -eq 1 ] ; then
    echo "ERROR: --model needs a nickname" >&2
    exit 1
fi
DOMAIN_NAME=${DOMAIN_NAME:-sdex}

# `stable` is not a domain. It is the standalone stable-pair market maker
# (STABLE_PLAN.md): live-only, no population, no LLM, so none of the domain machinery
# applies. It still gets its own container and volume, for the reason the domains do and
# one more -- a bot that quotes real money whenever it runs should not share a machine
# with a self-modifying agent that runs `exec` as root and may edit /opt/tools. The
# emperor is left permanently inert (v/emperor.sh.UNMANAGED is never removed), and the
# recorder and bot run as supervisor programs instead. See section 7b.
#
# `aqua_lp` is the second standalone bot, built the same way for the same reasons: the
# AQUA/USDC concentrated-LP measurement (AQUA_LP.md, "Live"), a read-only recorder that
# autostarts and a manager that holds a real range in the pool and never autostarts.
STANDALONE=0
case "$DOMAIN_NAME" in stable|aqua_lp) STANDALONE=1 ;; esac

cd "$REPO"

# ------------------------------------------------------- 1. can we do this at all

# --model <nick>: which LLM the revision agent uses, as one
# `export MASTER_AGENT_MODEL=<nick>` in v/env.sh. env.sh is sourced by emperor.sh after
# supervisor's `environment=MASTER_AGENT_MODEL=gpt`, so it wins for master-agent.py.
# It does NOT reach the emperor: emperor-agent.py reads EMPEROR_MODEL only, with no
# fallback here -- the two loops picked their models independently from 2026-10-02, and
# there is deliberately no create.sh flag for the emperor's; set EMPEROR_MODEL in
# v/env.sh by hand. Checked against master-agent.py's own
# MODEL_NICKNAMES because an unknown nickname there falls back to 'gpt' SILENTLY -- a
# typo here would otherwise run a container on a model nobody chose. Omitted, nothing
# is written and the image's default stands, exactly as before this flag existed.
if [ -n "$MODEL_NICK" ] ; then
    if [ "$DOMAIN_NAME" = stable ] || [ "$DOMAIN_NAME" = aqua_lp ] ; then
        echo "ERROR: --model means nothing for $DOMAIN_NAME: it runs no LLM" >&2
        exit 1
    fi
    known_nicks=$(sed -n '/^MODEL_NICKNAMES = {/,/^}/s/^ *'"'"'\([a-z0-9_]*\)'"'"':.*/\1/p' \
        master_agent/master-agent.py)
    if ! echo "$known_nicks" | grep -qx "$MODEL_NICK" ; then
        echo "ERROR: unknown --model '$MODEL_NICK'. master_agent/master-agent.py knows:" >&2
        echo "$known_nicks" | sed 's/^/         /' >&2
        exit 1
    fi
fi
if [ -e $CONTAINERNAME ] ; then
    echo "ERROR: $CONTAINERNAME already exists for this worktree" >&2
    echo "       one container per v/ directory. Remove it (and the container it" >&2
    echo "       names) first, or use another worktree." >&2
    exit 1
fi

PACING_LINES=
TEMPLATE_URL=
if [ "$STANDALONE" -eq 0 ] ; then

DOMAIN_SRC="master_agent/domain_${DOMAIN_NAME}.py"
if [ ! -f "$DOMAIN_SRC" ] ; then
    echo "ERROR: no such domain '$DOMAIN_NAME' -- $DOMAIN_SRC does not exist." >&2
    echo "       available:" >&2
    for f in master_agent/domain_*.py ; do
        n=${f#master_agent/domain_} ; n=${n%.py}
        echo "         $n" >&2
    done
    exit 1
fi

# Which template repo this domain clones its spawns from. Read out of the domain module
# rather than kept in a table here: TEMPLATE_REPO is the source of truth (and the mapping
# is not mechanical -- DOMAIN=sdex_maker clones /opt/template_repo_maker), so a table here
# would be a second copy of it, free to drift. The container re-answers the same question
# from the imported module at the end and the two are compared.
TEMPLATE_URL=$(sed -n "s|^TEMPLATE_REPO *=.*\(file:///opt/template_repo[A-Za-z0-9_]*\).*|\1|p" \
    "$DOMAIN_SRC" | head -1)
if [ -z "$TEMPLATE_URL" ] ; then
    echo "ERROR: could not find a file:///opt/template_repo... TEMPLATE_REPO in" >&2
    echo "       $DOMAIN_SRC. A domain whose seed genome lives somewhere else cannot" >&2
    echo "       be bootstrapped by this script; set it up by hand." >&2
    exit 1
fi
TEMPLATE_DIR=${TEMPLATE_URL#file:///opt/}
if [ ! -d "$TEMPLATE_DIR" ] ; then
    echo "ERROR: domain '$DOMAIN_NAME' seeds from $TEMPLATE_URL, but ./$TEMPLATE_DIR" >&2
    echo "       does not exist in this repo, so there is nothing to git-init and no" >&2
    echo "       strategy could ever be spawned. Either add ./$TEMPLATE_DIR (a main.py" >&2
    echo "       and a config.json is the whole of it) or point the domain's template" >&2
    echo "       override env var at a repo that does exist." >&2
    exit 1
fi

# copy.sh only deploys the directories it knows about. A template that is not in its
# SYNCED_DIRS would be git-inited here and then never updated by a deploy, which is a
# worse failure than refusing now: the container would run a template frozen at creation.
if ! grep -q "SYNCED_DIRS=.*\b${TEMPLATE_DIR}\b" copy.sh ; then
    echo "ERROR: $TEMPLATE_DIR is not in copy.sh's SYNCED_DIRS, so ./copy.sh --to would" >&2
    echo "       never deploy it. Add it there first." >&2
    exit 1
fi

# How fast this domain wants to be run, as `export K=V` lines for v/env.sh below. Read the
# same way TEMPLATE_URL was: out of the domain module, which is where cadence belongs (see
# domain.py's group 8). Empty for every domain but null, which means "the image's
# settings are right for me".
#
# Parsed, not imported -- domain.pacing_from_source ast-parses the file, so this cannot
# fail because the host has no `requests` or no /opt. Validation lives in domain.py beside
# the contract, and a domain that fails it is refused HERE, before anything is created:
# these lines are sourced as root by emperor.sh, and a half-built volume is easier to
# explain than an env.sh with someone else's shell in it.
if command -v python3 >/dev/null 2>&1 ; then
    PACING_LINES=$(python3 -c '
import sys
sys.path.insert(0, "master_agent")
import domain
for k, v in domain.pacing_from_source(sys.argv[1]).items():
    print(f"export {k}={v}")
' "$DOMAIN_SRC") || {
        echo "ERROR: $DOMAIN_SRC declares a PACING that cannot be written into env.sh" >&2
        echo "       (see the traceback above, and domain.py's group 8)." >&2
        exit 1
    }
else
    echo "WARNING: no python3 on the host, so $DOMAIN_SRC's PACING (if it declares one)" >&2
    echo "         will not reach v/env.sh: this container will run at the image's" >&2
    echo "         cadence. Add the exports to v/env.sh by hand if that matters." >&2
fi

fi  # STANDALONE -eq 0

if [ "$REUSE_VOLUME" -eq 0 ] && [ -d v ] && [ -n "$(ls -A v 2>/dev/null)" ] ; then
    echo "ERROR: ./v already exists and is not empty. That is a live volume -- this" >&2
    echo "       script git-inits repos and rewrites env.sh inside it. Move it aside," >&2
    echo "       or pass --reuse-volume if you really mean to bootstrap over it." >&2
    exit 1
fi

if ! docker image inspect "$IMAGE" >/dev/null 2>&1 ; then
    echo "ERROR: image $IMAGE not found. Build it, or set AGENT_IMAGE." >&2
    exit 1
fi

# The key. Taken from the environment if it is already exported, otherwise lifted out of
# the host's gitignored env.sh. Absence is a WARNING, not an error: paper trading and
# culling work fine without a model, they just do not evolve -- which is exactly what
# emperor.sh says about a missing venv, and is a legitimate way to bring a domain up.
API_KEY=${OLLAMA_API_KEY:-}
if [ -z "$API_KEY" ] ; then
    for f in env.sh scripts/env.sh ; do
        [ -f "$f" ] || continue
        API_KEY=$(sed -n 's/^[[:space:]]*export[[:space:]]*OLLAMA_API_KEY=//p' "$f" \
            | tr -d '"'"'" | head -1)
        [ -n "$API_KEY" ] && break
    done
fi
if [ -z "$API_KEY" ] && [ "$STANDALONE" -eq 0 ] ; then
    echo "WARNING: no OLLAMA_API_KEY found (not in the environment, not in ./env.sh)." >&2
    echo "         v/env.sh will be written with an empty key: the population will run" >&2
    echo "         and be scored, but every revision will fail. Fill it in before start." >&2
fi

# ---------------------------------------------------------- 2. pick a container name
# find the first unused container name ssr_agentNN, starting at NN=00
existing=$(docker ps -a --format '{{.Names}}')
name=
n=0
while [ "$n" -lt 100 ]; do
    candidate=$(printf 'ssr_agent%02d' "$n")
    if ! echo "$existing" | grep -qx "$candidate"; then
        name=$candidate
        break
    fi
    n=$((n + 1))
done

if [ -z "$name" ]; then
    echo "no available container name (ssr_agent00-ssr_agent99 all taken)" >&2
    exit 1
fi

if [ "$DOMAIN_NAME" = stable ] ; then
    echo "mode:      stable (standalone market maker; emperor permanently inert)"
elif [ "$DOMAIN_NAME" = aqua_lp ] ; then
    echo "mode:      aqua_lp (standalone concentrated-LP measurement; emperor permanently inert)"
else
    echo "domain:    $DOMAIN_NAME  (seeds from $TEMPLATE_URL)"
fi
echo "container: $name"
echo "image:     $IMAGE"
echo ""

# Nothing is torn down automatically on failure. A half-built volume with a stopped
# container beside it is debuggable; a script that deletes both leaves nothing to look at,
# and `docker rm -f` on the wrong name because a variable was empty is unrecoverable.
CONTAINER_CREATED=0
on_error() {
    echo "" >&2
    echo "create.sh FAILED. Nothing was removed. To start over:" >&2
    [ "$CONTAINER_CREATED" -eq 1 ] && echo "    docker rm -f $name" >&2
    echo "    rm -f $CONTAINERNAME" >&2
    echo "    rm -rf ./v          # only if you are sure it holds nothing you want" >&2
}
trap on_error ERR

# --------------------------------------------------------- 3. lay out the volume
echo "--- laying out ./v"
mkdir -p v v/agents v/strategies v/trades v/emperor_logs v/stable v/aqua_lp

# The kill switch goes in BEFORE the container is ever started, so supervisor's emperor
# comes up inert and cannot run a cycle against a volume that has no venv, no repos and
# no env.sh yet. Removed at the very end, after the container is stopped again.
# NOJOBS does the same for emperor.sh's startup domain-jobs hook, which runs even when
# UNMANAGED: no domain daemon may start against a volume that is still being built.
touch v/emperor.sh.UNMANAGED v/emperor.sh.NOJOBS

echo "--- ./copy.sh --to"
./copy.sh --to

# ------------------------------------------------------------------ 4. env.sh
# Not deployed by copy.sh on purpose (it holds the key, and copy.sh --to explicitly
# removes scripts/env.sh before deploying scripts/). This is the only place DOMAIN is
# set for the running system, so it is what makes `create.sh <domain>` mean anything.
echo "--- writing v/env.sh (DOMAIN=$DOMAIN_NAME)"
cat > v/env.sh <<ENV_EOF
# source this file
#
# Written by create.sh. Not tracked, not deployed by copy.sh.

. /opt/agents/venv/bin/activate

export COLORTERM=
export CLAUDE_CODE_DISABLE_MOUSE=1
export OLLAMA_API_KEY=$API_KEY
export DOMAIN=$DOMAIN_NAME
ENV_EOF
if [ -n "$MODEL_NICK" ] ; then
    cat >> v/env.sh <<ENV_EOF

# From create.sh --model. Beats supervisor's environment= line; see create.sh.
export MASTER_AGENT_MODEL=$MODEL_NICK
ENV_EOF
    echo "--- model: MASTER_AGENT_MODEL=$MODEL_NICK"
fi
if [ "$STANDALONE" -eq 1 ] ; then
    cat >> v/env.sh <<'ENV_EOF'

# DOMAIN=$DOMAIN_NAME names no domain module, on purpose: if v/emperor.sh.UNMANAGED is
# ever removed from this volume, monitor.py fails at domain.get() instead of running a
# population against the account this container's live bot is trading on.
ENV_EOF
fi
if [ -n "$PACING_LINES" ] ; then
    {
        echo ""
        echo "# Cadence, from ${DOMAIN_SRC}'s PACING. Sourced by emperor.sh before it reads"
        echo "# EMPEROR_RUN_HOURS or launches monitor.py, so these beat the image's"
        echo "# supervisor environment= line for both processes."
        echo "$PACING_LINES"
    } >> v/env.sh
    echo "--- cadence for $DOMAIN_NAME:"
    echo "$PACING_LINES" | sed 's/^/      /'
fi
chmod 600 v/env.sh

# ------------------------------------------------------------- 5. the git repos
# Done on the host, not in the container: git here already has an identity, this repo's
# own history is the source of the differential baseline below, and a .git created by root
# inside the container is the exact thing that makes a later `copy.sh --to` half-deploy.
GIT_ID=(-c user.name=Bootstrapping\ Bot -c user.email=bot@example.com)

# init_repo <dir> <watched|seed>
#
# The .gitignore check is fatal for a WATCHED repo and a warning for a SEED one, because
# the consequence differs by a lot. /opt/master_agent and /opt/tools are watched by
# monitor.py's check_boundary_integrity(): one untracked __pycache__ there and the next
# cycle prints LIVE TRADING HALTED. Both directions of copy.sh use `cp dir/*`, which does
# not match dotfiles, so the .gitignore is deployed by name -- and a template repo that
# arrived without one only means its clones commit their own state.json, which is untidy
# and harmless. scripts/selftest.sh checks the same thing from the other side.
init_repo() {
    local dir="$1" kind="$2"
    if [ -d "$dir/.git" ] ; then
        echo "    $dir already a git repo -- left alone"
        return 0
    fi
    if [ ! -f "$dir/.gitignore" ] ; then
        if [ "$kind" = watched ] ; then
            echo "ERROR: $dir has no .gitignore. The first __pycache__ or cache write" >&2
            echo "       there would leave an untracked file and halt live trading. Add" >&2
            echo "       one to the matching directory in this repo and re-run." >&2
            return 1
        fi
        echo "WARNING: $dir has no .gitignore, so every clone of it will commit its own" >&2
        echo "         state.json and __pycache__. Untidy, not fatal." >&2
    fi
    git "${GIT_ID[@]}" -C "$dir" init -q
    git "${GIT_ID[@]}" -C "$dir" add -A
    git "${GIT_ID[@]}" -C "$dir" commit -q -m "initial import by create.sh ($DOMAIN_NAME)"
    echo "    $dir  $(git -C "$dir" rev-parse --short HEAD)"
}

echo "--- git repos"
init_repo v/master_agent watched
init_repo v/tools watched

# A stable container clones nothing and runs no self-test, so it needs neither the
# template repos nor the baseline branch. /opt/tools stays a repo: it holds the money
# boundary, and its history is how an unexpected edit there would be noticed.
if [ "$STANDALONE" -eq 0 ] ; then

# EVERY template repo copy.sh deployed, not just this domain's. Only $TEMPLATE_DIR is
# needed to spawn strategies today, but the others are all sitting in /opt as ordinary
# directories, and two things trip over that: /opt/st.sh loops `for f in master_agent
# template_repo* tools` and prints a `fatal: not a git repository` for each one, and
# switching a container to another domain by editing DOMAIN in v/env.sh would leave it
# unable to clone at all. git-initing them costs one commit each and removes both traps.
for d in v/template_repo* ; do
    [ -d "$d" ] || continue
    init_repo "$d" seed
done

# The differential baseline for selftest_domain.py. Its search is content-addressed --
# the newest commit of monitor.py that still defines the three functions that moved into
# domain_sdex -- and the repo just created has a one-commit history, so that search finds
# nothing and EVERY differential check silently skips. A green run that verified nothing
# is worse than a red one, so scripts/selftest.sh looks for a `domain-baseline` branch as
# its fallback and this is what puts one there, imported from the mirror's history.
#
# Built with hash-object/mktree/commit-tree rather than a checkout: an orphan branch made
# by `git checkout --orphan` would rewrite the working tree of a repo the container is
# about to run out of.
echo "--- domain-baseline branch"
MARKERS=('def _config_is_sane(' 'def fetch_marks_for_cycle(' 'def apply_seed_thresholds(')
baseline_commit=
for c in $(git -C "$REPO" log --format=%H -n200 -- master_agent/monitor.py) ; do
    blob=$(git -C "$REPO" show "$c:master_agent/monitor.py" 2>/dev/null) || continue
    ok=1
    for m in "${MARKERS[@]}" ; do
        case "$blob" in *"$m"*) ;; *) ok=0 ; break ;; esac
    done
    [ "$ok" -eq 1 ] && { baseline_commit=$c ; break ; }
done
if [ -z "$baseline_commit" ] ; then
    echo "WARNING: no pre-refactor monitor.py in this repo's history (searched for" >&2
    echo "         ${MARKERS[*]}). /opt/selftest.sh will report that it could not find a" >&2
    echo "         baseline; every differential check there will skip." >&2
elif git -C v/master_agent rev-parse --verify -q domain-baseline >/dev/null ; then
    echo "    domain-baseline already exists -- left alone"
else
    # All three files selftest_domain.py reads out of the baseline commit, not just
    # monitor.py: it also loads master-agent.py (for the revision-prompt differential --
    # the file has a hyphen and cannot be imported, so it is read as a blob) and
    # tools.json. Missing either only costs those sections, so they are optional here;
    # monitor.py is the one that must be there.
    tree_input=
    for f in monitor.py master-agent.py tools.json ; do
        git -C "$REPO" cat-file -e "$baseline_commit:master_agent/$f" 2>/dev/null || continue
        b=$(git -C "$REPO" show "$baseline_commit:master_agent/$f" \
            | git -C v/master_agent hash-object -w --stdin)
        tree_input="${tree_input}100644 blob $b	$f
"
    done
    t=$(printf '%s' "$tree_input" | git -C v/master_agent mktree)
    c=$(GIT_AUTHOR_NAME='Bootstrapping Bot' GIT_AUTHOR_EMAIL=bot@example.com \
        GIT_COMMITTER_NAME='Bootstrapping Bot' GIT_COMMITTER_EMAIL=bot@example.com \
        git -C v/master_agent commit-tree "$t" \
            -m "pre-refactor baseline, imported from mirror ${baseline_commit:0:12}")
    git -C v/master_agent branch domain-baseline "$c"
    echo "    domain-baseline -> ${c:0:12} (mirror ${baseline_commit:0:12})"
fi

fi  # STANDALONE -eq 0

# ------------------------------------------------------------- 6. the container
echo ""
echo "--- starting container $name (emperor inert: v/emperor.sh.UNMANAGED)"
docker run -d --name "$name" \
    --volume "$REPO/v:/opt" \
    "$IMAGE" \
    supervisord -c /etc/supervisor/supervisord.conf -n >/dev/null
CONTAINER_CREATED=1
echo "$name" > $CONTAINERNAME

# Everything in /opt is owned by the host user, and everything in the container runs as
# root. Without this git refuses every one of those repos as "dubious ownership", which
# takes out check_boundary_integrity, emperor.sh's self-commits and every strategy clone
# at once. Stored in the container's own filesystem, so it survives start/stop.
docker exec "$name" git config --global --add safe.directory '*'

echo "--- building /opt/agents/venv with the image's interpreter (this takes a while)"
docker exec "$name" sh -c '
    set -e
    python3 -m venv /opt/agents/venv
    /opt/agents/venv/bin/pip install --quiet --upgrade pip
    /opt/agents/venv/bin/pip install --quiet -r /opt/agents/requirements.txt
'

# `apply_patch` on PATH, as a bare command.
#
# The revision models are trained on codex's apply_patch and reach for it as a SHELL
# command -- `apply_patch <<'PATCH' ... PATCH` through the exec tool -- far more often
# than as a tool call: all eight logged attempts in the 2026-08-21 cycles were the shell
# form, and every one died with `/bin/sh: 1: apply_patch: not found`. Registering it in
# tools.json alone would therefore have caught none of them. The implementation is
# /opt/tools/apply_patch.py (deployed by copy.sh with the rest of tools/), and this is
# the only thing that makes the name resolve.
#
# Not a symlink into /opt/tools: that directory is a watched git repo, and a link named
# `apply_patch` living in it would show up as an untracked file and trip
# check_boundary_integrity. The link lives in /usr/local/bin and points inward.
#
# An EXISTING container predating this gets it with one command:
#   docker exec $(cat .containername) ln -sf /opt/tools/apply_patch.py /usr/local/bin/apply_patch
docker exec "$name" sh -c '
    chmod +x /opt/tools/apply_patch.py
    ln -sf /opt/tools/apply_patch.py /usr/local/bin/apply_patch
'

# The venv was created by root. Hand /opt back to the invoking user or the next
# `./copy.sh --to` half-deploys against root-owned files -- silently, because callers
# routinely redirect it to /dev/null.
docker exec "$name" chown -R "$(id -u):$(id -g)" /opt

# ------------------------------------------------------------ 7. prove it works
if [ "$STANDALONE" -eq 0 ] ; then
    echo "--- verifying"
    docker exec "$name" /opt/agents/venv/bin/python -c 'import ollama' \
        || { echo "ERROR: the venv cannot import ollama" >&2 ; false ; }
    echo "    venv can import ollama"

    # The shim above is the whole reason the models' `apply_patch <<'PATCH'` reflex works, and
    # a broken one is invisible until it costs an emperor window -- the failure looks exactly
    # like the "not found" it was built to fix. Prove the name resolves and the parser runs.
    docker exec "$name" sh -c 'command -v apply_patch >/dev/null && apply_patch --help >/dev/null' \
        || { echo "ERROR: apply_patch is not callable in the container" >&2 ; false ; }
    echo "    apply_patch resolves on PATH"

    # Numerai's stack is in requirements.txt for every domain, but only checked for the
    # one that needs it: lightgbm's wheel links libgomp, which the image may not ship,
    # and that should not be able to fail an sdex bootstrap.
    if [ "$DOMAIN_NAME" = numerai ] ; then
        docker exec "$name" /opt/agents/venv/bin/python -c \
            'import numerapi, numerai_tools, pyarrow, lightgbm, sklearn, cloudpickle' \
            || { echo "ERROR: the venv cannot import the numerai stack (lightgbm needs libgomp1 in the image)" >&2 ; false ; }
        echo "    venv can import numerapi, numerai_tools, pyarrow, lightgbm"
    fi

    container_template=$(docker exec -e "DOMAIN=$DOMAIN_NAME" -w /opt/master_agent "$name" \
        /opt/agents/venv/bin/python -c "
    import sys
    sys.path.insert(0, '/opt/tools')
    import domain
    mod = domain.get()
    problems = domain.check(mod)
    for p in problems:
        print('CONTRACT ' + p, file=sys.stderr)
    sys.exit(1) if problems else print(mod.TEMPLATE_REPO)
    ")
    echo "    domain_$DOMAIN_NAME imports and satisfies the contract"

    if [ "$container_template" != "$TEMPLATE_URL" ] ; then
        echo "ERROR: the domain module in the container seeds from $container_template," >&2
        echo "       but this script git-inited $TEMPLATE_URL. The template override env" >&2
        echo "       var is probably set, or v/ is out of date." >&2
        false
    fi
    echo "    seed genome $TEMPLATE_URL is a git repo with a commit"

    # The web UI. The link holds its sign-in token; `ui.sh url` prints it again.
    docker exec "$name" /opt/ui.sh install >/dev/null \
        || { echo "ERROR: /opt/ui.sh install failed" >&2 ; false ; }
    echo "    web UI installed"
else
    echo "--- verifying"
    docker exec "$name" /opt/agents/venv/bin/python -c 'import requests, stellar_sdk' \
        || { echo "ERROR: the venv cannot import requests and stellar_sdk" >&2 ; false ; }
    echo "    venv can import requests and stellar_sdk"

    # The signing identity (/root/.config/stellar) is not built here, and only the old
    # image agenttest:v1 has one: see docker/README.md. `keys address` proves it is
    # present without ever printing the secret.
    address=$(docker exec "$name" stellar keys address claudio) \
        || { echo "ERROR: the image has no 'claudio' stellar identity (docker/README.md)" >&2 ; false ; }
    echo "    signing identity claudio -> $address"

fi
if [ "$DOMAIN_NAME" = stable ] ; then
    docker exec -e STABLE_DIR=/tmp/stable-verify "$name" /opt/agents/venv/bin/python -c "
import sys
sys.path.insert(0, '/opt/tools')
import stable_maker
cfg, reason = stable_maker.validate_config({})
sys.exit(reason) if reason else print('    stable_maker imports; default config is valid')
"

    # ------------------------------------------------------- 7b. supervisor programs
    # Written into the container's own filesystem, which survives stop/start and is
    # rebuilt by this script on recreate -- the image's emperor.conf lives there too.
    #
    # The recorder autostarts: it never signs anything, and a day it does not record is
    # a day that cannot be recovered. The maker does NOT: while it runs it quotes real
    # money, so going live is always an explicit `/opt/stable.sh start`. Once started,
    # supervisor restarts it if it dies, because a dead maker leaves its offers resting
    # with nothing watching them. A container restart does not bring it back; offers rest
    # until it is started again, which is the stop behaviour STABLE_PLAN.md chose.
    echo "--- supervisor programs for the recorder and the maker"
    docker exec -i "$name" sh -c 'cat > /etc/supervisor/conf.d/stable.conf' <<'SUPERVISOR_EOF'
[program:stable_recorder]
command=/opt/agents/venv/bin/python -u /opt/tools/stable_recorder.py --daemon
directory=/opt
autostart=true
autorestart=true
startsecs=5
stdout_logfile=/opt/stable/stable_recorder.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=3
redirect_stderr=true
stopsignal=TERM

[program:stable_maker]
command=/opt/agents/venv/bin/python -u /opt/tools/stable_maker.py
directory=/opt
autostart=false
autorestart=true
startsecs=10
stdout_logfile=/opt/stable/stable_maker.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=3
redirect_stderr=true
stopsignal=TERM
SUPERVISOR_EOF
    echo "    /etc/supervisor/conf.d/stable.conf"
elif [ "$DOMAIN_NAME" = aqua_lp ] ; then
    docker exec -e AQUA_LP_DIR=/tmp/aqua_lp-verify "$name" /opt/agents/venv/bin/python -c "
import sys
sys.path.insert(0, '/opt/tools')
import aquarius, aqua_lp_trader, aqua_lp_manager, aqua_lp_recorder
cfg, reason = aqua_lp_manager.validate_config({})
sys.exit(reason) if reason else print('    aqua_lp_manager imports; default config is valid')
"

    # Same shape and the same reasons as stable.conf above: the recorder never signs and
    # autostarts, because an unrecorded day is unrecoverable; the manager holds a real
    # range and never autostarts, so going live is always `/opt/aqua_lp.sh start`. A
    # stopped manager leaves its range in the pool, where it simply stops earning once
    # the price leaves it.
    echo "--- supervisor programs for the recorder and the manager"
    docker exec -i "$name" sh -c 'cat > /etc/supervisor/conf.d/aqua_lp.conf' <<'SUPERVISOR_EOF'
[program:aqua_lp_recorder]
command=/opt/agents/venv/bin/python -u /opt/tools/aqua_lp_recorder.py --daemon
directory=/opt
autostart=true
autorestart=true
startsecs=5
stdout_logfile=/opt/aqua_lp/aqua_lp_recorder.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=3
redirect_stderr=true
stopsignal=TERM

[program:aqua_lp_manager]
command=/opt/agents/venv/bin/python -u /opt/tools/aqua_lp_manager.py
directory=/opt
autostart=false
autorestart=true
startsecs=10
stdout_logfile=/opt/aqua_lp/aqua_lp_manager.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=3
redirect_stderr=true
stopsignal=TERM
SUPERVISOR_EOF
    echo "    /etc/supervisor/conf.d/aqua_lp.conf"
fi

# --------------------------------------------------------------- 8. leave it stopped
echo ""
docker stop "$name" >/dev/null
trap - ERR
echo ""

if [ "$DOMAIN_NAME" = aqua_lp ] ; then
    # v/emperor.sh.UNMANAGED is deliberately left in place, forever, as for stable.
    echo "$name is ready (aqua_lp measurement; the recorder starts with the container,"
    echo "the manager does not). Start it, then:"
    echo "    docker start $name"
    echo "    docker exec $name /opt/aqua_lp.sh dry-run    # what it would do, submits nothing"
    echo "    docker exec $name /opt/aqua_lp.sh start      # LIVE from here on"
    echo "    docker exec $name /opt/aqua_lp.sh report"
    exit 0
fi
if [ "$STANDALONE" -eq 1 ] ; then
    # v/emperor.sh.UNMANAGED is deliberately left in place, forever: this container
    # runs no emperor and no population.
    echo "$name is ready (stable market maker; the recorder starts with the container,"
    echo "the maker does not). Start it, then:"
    echo "    docker start $name"
    echo "    docker exec $name /opt/stable.sh dry-run     # prints orders, submits nothing"
    echo "    docker exec $name /opt/stable.sh start       # LIVE from here on"
    echo "    docker exec $name /opt/stable.sh status"
    exit 0
fi

echo "--- stopped container (the emperor stays off: v/emperor.sh.UNMANAGED)"
rm -f v/emperor.sh.NOJOBS

echo ""
echo "$name is ready. Start it with:"
echo "    docker start $name"
echo "    docker exec $name /opt/ui.sh url      # the link to its web UI"
echo ""
echo "That starts the domain's background jobs but no cycles. For one cycle, or continuous:"
echo "    docker exec -it $name /opt/once.sh"
echo "    docker exec -it $name /opt/once.sh --run"
echo "(touch v/emperor.sh.NOJOBS before starting to keep the background jobs down too.)"

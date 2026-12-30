#!/bin/bash

# Operator script, run inside the container:
#
#   docker exec -it $(cat .containername) /opt/once.sh [...]
#
#   once.sh              one cycle of the monitor, captured to a log, then exit
#   once.sh --run        the same, but keep cycling until stopped
#   once.sh --strategy NAME [--show | --edit] [--yes]
#                        stop NAME, have the model revise it in place, check the result and
#                        restart it. If the revision fails, the old version is restored.
#                        First asks whether to view or edit the prompt, go or abort:
#                          --show  print the prompt
#                          --edit  open it in $EDITOR (default vim)
#                          --yes   do not ask (required when there is no terminal)
#                          --prompt-stdin  read the whole prompt from stdin (the web UI)
#
# Neither form does any of the emperor's self-revision; that is `emperor.sh --once`.
#
# The model is a nickname from master-agent.py's MODEL_NICKNAMES, taken from the caller's
# MASTER_AGENT_MODEL, else the one in env.sh, else qwen:
#
#   docker exec -it -e MASTER_AGENT_MODEL=glm $(cat .containername) /opt/once.sh
#
# Cloud revisions stop at a monthly cap: REVISION_CAP_PER_MONTH in env.sh (default 300, or
# off), in units of one gpt revision; glm costs 10. See master_agent/revision_budget.py.
#
# In cycle mode an unknown nickname silently becomes gpt; --strategy refuses it.
#
# Exits with monitor.py's status. Refuses to run beside another monitor.py.

usage() {
    sed -n '3,/^$/s/^# \{0,1\}//p' "$0"
    exit "${1:-2}"
}

RUN=
STRATEGY=
REVISE_ARGS=()
while [ $# -gt 0 ] ; do
    case "$1" in
        --run) RUN=1 ;;
        --strategy)
            case "$2" in ''|-*) echo "--strategy needs a name" >&2 ; usage ;; esac
            STRATEGY=$2
            shift ;;
        --show|--edit|--yes|--prompt-stdin) REVISE_ARGS+=("$1") ;;
        -h|--help) usage 0 ;;
        *) echo "unknown argument: $1" >&2 ; usage ;;
    esac
    shift
done
if [ -n "$STRATEGY" ] && [ -n "$RUN" ] ; then
    echo "--strategy and --run do not go together" >&2 ; usage
fi
if [ -z "$STRATEGY" ] && [ ${#REVISE_ARGS[@]} -gt 0 ] ; then
    echo "${REVISE_ARGS[*]} only applies to --strategy" >&2 ; usage
fi

cd /opt || exit 1

# Captured before env.sh is sourced, because env.sh may set MASTER_AGENT_MODEL itself and
# the caller's choice has to win over it.
CALLER_MODEL=$MASTER_AGENT_MODEL
. ./env.sh
export MASTER_AGENT_MODEL=${CALLER_MODEL:-${MASTER_AGENT_MODEL:-qwen}}
echo "model: $MASTER_AGENT_MODEL"

# The venv's python, by path as in emperor.sh. env.sh normally activates the venv, but the
# system python3 cannot import ollama, and then every revision fails.
PYTHON=/opt/agents/venv/bin/python
[ -x "$PYTHON" ] || PYTHON=python3

# Checked here as well as in monitor.py: the exit file touched below would otherwise stop
# the monitor that is already running, after ours had refused to start.
LOCK_PID=$(cat /opt/run/.monitor.lock 2>/dev/null)
if [ -n "$LOCK_PID" ] && tr '\0' ' ' 2>/dev/null < "/proc/$LOCK_PID/cmdline" | grep -q monitor.py ; then
    echo "monitor.py is already running (pid $LOCK_PID). Stop it first; if the emperor is" >&2
    echo "running it, touch /opt/emperor.sh.UNMANAGED and restart the container." >&2
    exit 1
fi

DSTR=`date +%s`
LOG=${ONCE_LOG:-/opt/emperor_logs/monitor-once-$DSTR.log}     # the web UI names its own
mkdir -p /opt/run

echo starting market recorder...
"$PYTHON" monitor.py --ensure-recorder < /dev/null

# CYCLE_SLEEP is not set here: it lives in env.sh (sourced above), from the domain's
# PACING dict, so once.sh and emperor.sh run the monitor at the same cadence.

# To revise by hand through Claude Code instead of a model, in cycle mode: monitor.py dumps
# the revision prompt to /opt/run/pending_revision.md and blocks the whole cycle until
# `master-agent.py revision-done <name>` is run. See v/strategies/CLAUDE.md.
#export REVISION_MODE=manual

date > $LOG
echo Logging to $LOG

# Everything goes through tee, because monitor.py can pause and ask for something, and that
# has to reach this terminal and not just the log.
if [ -n "$STRATEGY" ] ; then
    # In the foreground, unlike the cycle below, so that it can use the terminal and Ctrl-C
    # reaches it. tee ignores the signals that monitor.py cleans up after, or its last
    # messages would have nowhere to go.
    "$PYTHON" -u monitor.py --revise "$STRATEGY" "${REVISE_ARGS[@]}" 2>&1 \
        | (trap '' INT TERM HUP ; exec tee -a $LOG)
    RC=${PIPESTATUS[0]}
else
    # Read at the first cycle-boundary sleep. One left over from a killed run would end
    # --run early.
    rm -f /opt/run/.monitor.py.exit
    if [ -z "$RUN" ] ; then
        touch /opt/run/.monitor.py.exit
    fi
    ( set -o pipefail ; "$PYTHON" -u monitor.py 2>&1 | tee -a $LOG ) &
    echo waiting for exit...
    wait $!
    RC=$?
fi

echo "=== Monitor Exited ($RC) ===" >> $LOG
date >> $LOG
exit $RC

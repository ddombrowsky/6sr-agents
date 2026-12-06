#!/bin/bash

# In lieu of the emporor.sh script, do one loop of the monitor,
# capturing the log, and exit.
# The difference between this and the `emperor.sh --once` call
# is that this doesn't do any of the emperor revision stuff.

RUN=
if [ "$1" = "--run" ] ; then
    RUN=1
fi

# Captured before env.sh is sourced: env.sh sets MASTER_AGENT_MODEL itself, so reading
# it afterwards would always see env.sh's value and never the caller's.
CALLER_MODEL=$MASTER_AGENT_MODEL

. env.sh

DSTR=`date +%s`
LOG=/opt/emperor_logs/monitor-once-$DSTR.log

mkdir -p /opt/run
echo starting market recorder...
python3 monitor.py --ensure-recorder

# CYCLE_SLEEP is not set here: it lives in env.sh (sourced above), from the domain's
# PACING dict, so once.sh and emperor.sh run the monitor at the same cadence.
# Which Ollama model master-agent.py revises with (a MODEL_NICKNAMES key in
# master-agent.py: kimi, glm, ...). Pick per run with `MASTER_AGENT_MODEL=glm ./once.sh`;
# otherwise qwen (local qwen3.5:9b), regardless of what env.sh says. An unknown nickname silently falls back
# to gpt, so check the first revision transcript if in doubt. Ignored when
# REVISION_MODE=manual below, since that path never calls the model.
export MASTER_AGENT_MODEL=${CALLER_MODEL:-qwen}

# Revise by hand through Claude Code instead of the local model: monitor.py dumps the
# revision prompt to /opt/run/pending_revision.md and blocks the whole cycle
# until `master-agent.py revision-done <name>` is run. See v/strategies/CLAUDE.md for
# the human-side workflow. Comment out to go back to the local Ollama model.
#export REVISION_MODE=manual

date > $LOG
if [ -z "$RUN" ] ; then
    touch /opt/run/.monitor.py.exit
fi
# Piped through tee rather than redirected straight to $LOG: under REVISION_MODE=manual
# the cycle can pause and print a banner asking for action (what to read, what command
# to run to resume) -- that has to reach this terminal, not just the log file, or
# there'd be nothing here telling you to go do it.
python3 -u monitor.py 2>&1 | tee -a $LOG &

echo Logging to $LOG
echo waiting for exit...
wait

echo === Monitor Exited === >> $LOG
date >> $LOG

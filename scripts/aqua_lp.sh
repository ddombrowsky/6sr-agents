#!/bin/bash
# Operate the AQUA/USDC concentrated-LP measurement (AQUA_LP.md, "Live"), inside a
# container made by `./create.sh aqua_lp`, where the recorder and manager are supervisor
# programs.
#
#   /opt/aqua_lp.sh start       start the manager -- LIVE from here on
#   /opt/aqua_lp.sh stop        stop the manager; the range is LEFT in the pool, by design
#   /opt/aqua_lp.sh status      supervisor status, config, state, ranges, reward state
#   /opt/aqua_lp.sh dry-run     one manager pass that prints what it would do
#   /opt/aqua_lp.sh close-all   stop the manager and withdraw every range
#   /opt/aqua_lp.sh log         follow the manager's log
#   /opt/aqua_lp.sh report [H]  accrual vs the contract's model, last H hours (default 24)
#   /opt/aqua_lp.sh fund-paid [XLM] [--tx HASH] [--note TEXT]
#                               after sending XLM out of the XLM fund yourself, record it so
#                               the fund counts from zero again (default: its whole balance)
#
# The recorder starts with the container and never signs anything; it is only ever
# stopped by hand (`supervisorctl stop aqua_lp_recorder`). The manager never autostarts.

PYTHON=/opt/agents/venv/bin/python

# `supervisorctl status` exits non-zero for a merely STOPPED program, so the exit code
# cannot tell "stopped" from "not configured"; the message can.
if supervisorctl status aqua_lp_manager 2>&1 | grep -qi 'no such process\|refused\|no such file' ; then
    echo "aqua_lp_manager is not a supervisor program here. This script is for a" >&2
    echo "container made by './create.sh aqua_lp'." >&2
    exit 1
fi

# While this marker exists, emperor.sh's startup hook restarts the manager after a
# container restart (autostart=false only covers a container that was never started live).
# start writes it; stop and close-all remove it. Stop through this script, not a bare
# `supervisorctl stop`, or the manager comes back at the next restart.
WANTED=/opt/supervisor.wanted/aqua_lp_manager

case "$1" in
    start)
        supervisorctl status aqua_lp_recorder | grep -q RUNNING \
            || supervisorctl start aqua_lp_recorder
        mkdir -p "$(dirname "$WANTED")" && touch "$WANTED"
        supervisorctl start aqua_lp_manager
        ;;
    stop)
        rm -f "$WANTED"
        supervisorctl stop aqua_lp_manager
        ;;
    status)
        supervisorctl status aqua_lp_recorder aqua_lp_manager
        "$PYTHON" /opt/tools/aqua_lp_manager.py --status
        ;;
    dry-run)
        "$PYTHON" /opt/tools/aqua_lp_manager.py --dry-run
        ;;
    close-all)
        # Stopped first so a running pass cannot re-open what this withdraws.
        rm -f "$WANTED"
        supervisorctl stop aqua_lp_manager
        "$PYTHON" /opt/tools/aqua_lp_manager.py --close-all
        ;;
    log)
        tail -n 50 -F /opt/aqua_lp/aqua_lp_manager.log
        ;;
    report)
        "$PYTHON" /opt/tools/aqua_lp_recorder.py --report --hours "${2:-24}"
        ;;
    fund-paid)
        shift
        "$PYTHON" /opt/tools/aqua_lp_recorder.py --fund-paid "$@"
        ;;
    *)
        echo "usage: $0 start|stop|status|dry-run|close-all|log|report [hours]|fund-paid [xlm]" >&2
        exit 2
        ;;
esac

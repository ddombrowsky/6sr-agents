#!/bin/bash
# Operate the stable-pair market maker and its recorder (STABLE_PLAN.md), inside a
# container made by `./create.sh stable`, where both are supervisor programs.
#
#   /opt/stable.sh start      start the maker -- LIVE from here on
#   /opt/stable.sh stop       stop the maker; resting offers are LEFT on the book, by design
#   /opt/stable.sh status     supervisor status, the maker's state and latest net-worth row
#   /opt/stable.sh orders     our open offers: size in both tokens, price as b/a and a/b
#   /opt/stable.sh dry-run    one maker pass that prints its orders and submits nothing
#   /opt/stable.sh log        follow the maker's log
#   /opt/stable.sh report [H] are the parameters right for the market? (last H hours, 24)
#
# The recorder starts with the container and never signs anything; it is only ever
# stopped by hand (`supervisorctl stop stable_recorder`). The maker never autostarts.

PYTHON=/opt/agents/venv/bin/python

# `supervisorctl status` exits non-zero for a merely STOPPED program, so the exit code
# cannot tell "stopped" from "not configured"; the message can.
if supervisorctl status stable_maker 2>&1 | grep -qi 'no such process\|refused\|no such file' ; then
    echo "stable_maker is not a supervisor program here. This script is for a" >&2
    echo "container made by './create.sh stable'." >&2
    exit 1
fi

case "$1" in
    start)
        supervisorctl status stable_recorder | grep -q RUNNING \
            || supervisorctl start stable_recorder
        supervisorctl start stable_maker
        ;;
    stop)
        supervisorctl stop stable_maker
        ;;
    status)
        supervisorctl status stable_recorder stable_maker
        "$PYTHON" /opt/tools/stable_maker.py --status
        ;;
    orders)
        "$PYTHON" /opt/tools/stable_maker.py --orders
        ;;
    dry-run)
        "$PYTHON" /opt/tools/stable_maker.py --dry-run
        ;;
    log)
        tail -n 50 -F /opt/stable/stable_maker.log
        ;;
    report)
        "$PYTHON" /opt/tools/stable_report.py --hours "${2:-24}"
        ;;
    *)
        echo "usage: $0 start|stop|status|orders|dry-run|log|report [hours]" >&2
        exit 2
        ;;
esac

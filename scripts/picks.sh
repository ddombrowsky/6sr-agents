#!/bin/sh
#
# The operator's view of the dknfl domain: which lineups to enter, and how past ones did.
# See /opt/master_agent/dknfl_picks.py for the flags. From the host:
#
#     docker exec $(cat .containername) /opt/picks.sh [--dg N] [--top N] [--csv]
#     docker exec $(cat .containername) /opt/picks.sh --slates
#     docker exec $(cat .containername) /opt/picks.sh --results [dg]
cd /opt/master_agent || exit 1
DOMAIN=dknfl exec /opt/agents/venv/bin/python dknfl_picks.py "$@"

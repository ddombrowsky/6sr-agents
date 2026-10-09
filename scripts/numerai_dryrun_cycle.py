"""One monitor cycle with the revision budget forced to 0: no LLM calls, no credits.
Exits at the cycle's first sleep (EXIT_FILE). Integration test for a domain; not loop code.

    docker exec $(cat .containername) bash -c 'cd /opt/master_agent && . /opt/env.sh && python -u /opt/numerai_dryrun_cycle.py'
"""
import os
import sys
sys.path.insert(0, '/opt/master_agent')
import monitor
monitor._revision_budget = lambda: 0
monitor.EXIT_FILE.touch()
monitor.run()

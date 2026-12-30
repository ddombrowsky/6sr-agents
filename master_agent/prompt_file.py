"""The editable revision prompt: one text file holding the system prompt and the task.

`once.sh --strategy` lets the operator read or edit exactly what the revision model will be
sent. master-agent.py writes the file and later reads it back; monitor.py checks it still
parses after an edit, before anything is stopped. The format lives here so they cannot drift.
"""
from pathlib import Path

SYSTEM_MARK = '=====[ SYSTEM PROMPT ]====='
TASK_MARK = '=====[ TASK ]====='
_HEADER = ('Everything below the two marker lines is sent to the revision model as written.\n'
           'Edit either section, but keep both marker lines. This header is not sent.\n')


def write(path, system, task):
    Path(path).write_text(f'{_HEADER}\n{SYSTEM_MARK}\n{system}\n{TASK_MARK}\n{task}\n')


def read(path):
    """(system, task). Raises ValueError if the markers or either section are missing."""
    lines = Path(path).read_text().split('\n')
    at = {}
    for mark in (SYSTEM_MARK, TASK_MARK):
        found = [i for i, line in enumerate(lines) if line.strip() == mark]
        if len(found) != 1:
            raise ValueError(f'expected exactly one line reading {mark!r}, found {len(found)}')
        at[mark] = found[0]
    if at[TASK_MARK] < at[SYSTEM_MARK]:
        raise ValueError('the system prompt section must come before the task section')
    system = '\n'.join(lines[at[SYSTEM_MARK] + 1:at[TASK_MARK]]).strip()
    task = '\n'.join(lines[at[TASK_MARK] + 1:]).strip()
    if not system or not task:
        raise ValueError(f'the {"system prompt" if not system else "task"} section is empty')
    return system, task

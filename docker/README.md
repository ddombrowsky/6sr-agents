# Agent base image

`create.sh` runs every domain container from `agenttest:latest` (override with
`AGENT_IMAGE`). This directory rebuilds that image. It was reconstructed on 2026-12-01
from the hand-built original, which had been saved with `docker commit` and had no
Dockerfile.

## Build

    docker build -t agenttest:latest docker/

The build pulls current Ubuntu 26.04 patch releases, so package versions will be newer
than the original's. The package set is the same. Existing containers keep the image they
were created from.

## No secrets in the image

`agenttest:latest` holds no stellar identities and no passwords, and none should be added:
anyone who can run an image can read what is baked into it.

The original image is kept as `agenttest:v1`. It **does** contain the seed phrases of
`claudio`, `readonly` and `reflector-reader`. Never push it to a registry or `docker save` it
anywhere shared.

The two domains that sign, `stable` and `aqua_lp`, need `claudio` in
`/root/.config/stellar/identity/`, and `create.sh` refuses them without it. It cannot supply
the identity at run time yet (a read-only mount would do). Until then:

    AGENT_IMAGE=agenttest:v1 ./create.sh aqua_lp

## Files

* `Dockerfile`: packages, stellar-cli .deb, `agent` user, `strat` user (uid 1100, the loop's
  unprivileged user; see `master_agent/loop_user.py`), timezone, stellar networks
* `supervisord.conf`, `emperor.conf`: copied verbatim from the original image
* `login.sh`: root's `~/login.sh`, which sources `/opt/agents/env.sh` and the venv

# Agent base image

`create.sh` runs every domain container from `agenttest:latest` (override with
`AGENT_IMAGE`). This directory rebuilds that image. It was reconstructed on 2026-12-01
from the hand-built original, which had been saved with `docker commit` and had no
Dockerfile.

## Build

    docker build -t agenttest:base docker/

The build pulls current Ubuntu 26.04 patch releases, so package versions will be newer
than the original's. The package set is the same.

## Add the secrets (local only, never push)

The Dockerfile has no secrets on purpose. The original image had these baked in, and
the stable domains need them. `create.sh` fails unless `stellar keys address claudio`
works in the image:

* stellar identities `claudio` (signing), `readonly`, `reflector-reader`, under
  `/root/.config/stellar/identity/`
* optionally, a password for the `agent` user (it is locked here)

Add them in a throwaway container and commit the result as the local tag `create.sh`
uses. Each `keys add` prompts for the seed phrase, so it stays out of shell history and
image metadata:

    docker run -d --name agentkeys agenttest:base sleep infinity
    docker exec -it agentkeys stellar keys add claudio --seed-phrase
    docker exec -it agentkeys stellar keys add readonly --seed-phrase
    docker exec -it agentkeys stellar keys add reflector-reader --seed-phrase
    docker exec -it agentkeys passwd agent        # optional
    docker commit --change 'CMD ["supervisord","-c","/etc/supervisor/supervisord.conf","-n"]' \
        agentkeys agenttest:latest
    docker rm -f agentkeys

`agenttest:latest` then contains secrets. Do not push it to a registry or `docker save`
it anywhere shared.

## Files

* `Dockerfile`: packages, stellar-cli .deb, `agent` user, `strat` user (uid 1100, the loop's
  unprivileged user; see `master_agent/loop_user.py`), timezone, stellar networks
* `supervisord.conf`, `emperor.conf`: copied verbatim from the original image
* `login.sh`: root's `~/login.sh`, which sources `/opt/agents/env.sh` and the venv

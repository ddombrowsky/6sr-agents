# Base image for every agent domain container (create.sh's default AGENT_IMAGE).
#
# Reconstructed on 2026-12-01 from agenttest:latest. That image was built by hand and
# saved with `docker commit`, so it had no recipe. This file reproduces what is in it
# EXCEPT its secrets, which must never be baked into an image:
#
#   * stellar identities claudio, readonly, reflector-reader (seed phrases)
#   * the agent user's password (/root/.agent-pw)
#   * root's ssh keys, git user.name/email, shell history
#
# Build:
#   docker build -t agenttest:latest docker/
#
# Then add the identities create.sh expects. create.sh checks `stellar keys address
# claudio` for stable domains. See docker/README.md.
#
# /opt is empty here on purpose. create.sh bind-mounts the domain's v/ tree there and
# builds /opt/agents/venv with this image's interpreter.

FROM ubuntu:26.04

ARG DEBIAN_FRONTEND=noninteractive
ARG STELLAR_CLI_VERSION=27.0.0

# The original was unminimized (man pages and docs present). This step is optional.
# Remove it for a smaller image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends unminimize \
 && yes | unminimize \
 && rm -rf /var/lib/apt/lists/*

RUN apt-get update && apt-get install -y \
        build-essential \
        ca-certificates \
        curl \
        git \
        iputils-ping \
        jq \
        less \
        moreutils \
        netcat-openbsd \
        openssh-client \
        python3 \
        python3-dev \
        python3-flask \
        python3-pip \
        python3-psutil \
        python3-requests \
        python3-setuptools \
        python3-venv \
        sudo \
        supervisor \
        tini \
        ttyrec \
        tzdata \
        vim \
        vim-tiny \
 && rm -rf /var/lib/apt/lists/*

# stellar-cli is not in the Ubuntu archive. The original was installed from the release .deb.
RUN curl -fsSL -o /tmp/stellar-cli.deb \
        "https://github.com/stellar/stellar-cli/releases/download/v${STELLAR_CLI_VERSION}/stellar-cli_${STELLAR_CLI_VERSION}_amd64.deb" \
 && apt-get update \
 && apt-get install -y /tmp/stellar-cli.deb \
 && rm -rf /tmp/stellar-cli.deb /var/lib/apt/lists/*

RUN ln -sf /usr/share/zoneinfo/America/New_York /etc/localtime \
 && echo America/New_York > /etc/timezone

# uid 1001, in sudo and users, as in the original. The account is password-locked here.
# Set a password after build if you need one (the original's is a secret).
RUN useradd -m -u 1001 -s /bin/bash -c "Agent Smith,,," -G sudo,users agent

# Stellar networks (root's ~/.config/stellar). These are public settings, no keys.
RUN stellar network add pubnet \
        --rpc-url https://mainnet.sorobanrpc.com \
        --network-passphrase "Public Global Stellar Network ; September 2015" \
 && stellar network add mainnet \
        --rpc-url https://mainnet.sorobanrpc.com \
        --network-passphrase "Public Global Stellar Network ; September 2015" \
 && stellar network add testnet \
        --rpc-url https://soroban-testnet.stellar.org \
        --network-passphrase "Test SDF Network ; September 2023" \
 && stellar network use pubnet

# The evolutionary loop's unprivileged user. Name and uid must match USER and UID in
# master_agent/loop_user.py, which drops to it and still creates it on images without it.
# No sudo, no password, no stellar identity: only the public network setting, so price
# tools can read the chain. loop_user.py skips that step when the user already exists.
RUN useradd -m -u 1100 -s /bin/bash strat \
 && runuser -u strat -- env HOME=/home/strat stellar network add pubnet \
        --rpc-url https://mainnet.sorobanrpc.com \
        --network-passphrase "Public Global Stellar Network ; September 2015"

COPY supervisord.conf /etc/supervisor/supervisord.conf
COPY emperor.conf /etc/supervisor/conf.d/emperor.conf
COPY login.sh /root/login.sh
RUN printf 'set mouse=n\nset nohls\n' > /root/.vimrc \
 && mkdir -p /var/log/supervisor

CMD ["supervisord", "-c", "/etc/supervisor/supervisord.conf", "-n"]

# Python matches fleet CI (3.12); Debian's own python3 is older and a
# project pinning a newer-only package (e.g. ansible-core) could not
# install, so the in-sandbox gate failed where CI passed. Node 22 (for
# Claude Code and Node projects) comes from the official node image.
FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        ripgrep \
        shellcheck \
        jq \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s /usr/local/bin/python3 /usr/bin/python3

# jq: fleet scripts parse JSON with it, and CI runners have it. The
# /usr/bin/python3 link: scripts that pin that path (python3 -I) run as on
# a Debian host.

# Install Claude Code
RUN npm install -g @anthropic-ai/claude-code

# Home directory owned by the uid the container runs as. dtl passes it
# (compose build args HOME_UID/HOME_GID): the host uid, or 0 under
# rootless Docker, where container uid 0 is the host user.
ARG HOME_UID=1000
ARG HOME_GID=1000
RUN mkdir -p /home/claude/.claude && chown -R ${HOME_UID}:${HOME_GID} /home/claude

# Copy settings into Claude Code's config directory
COPY settings.json /home/claude/.claude/settings.json
RUN chown ${HOME_UID}:${HOME_GID} /home/claude/.claude/settings.json

ENV HOME=/home/claude
WORKDIR /workspace

ENTRYPOINT ["claude"]

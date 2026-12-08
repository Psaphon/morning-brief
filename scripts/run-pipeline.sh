#!/usr/bin/env bash
# scripts/run-pipeline.sh — build and run the pipeline container once
#
# Called by morning-brief.service (ExecStart). Picks the container user so the
# pipeline can write the bind-mounted data/ directory:
#   - rootless Docker: 0:0. Container uid 0 IS the host user there; any other
#     uid maps to an unrelated subordinate id that cannot write data/.
#   - rootful Docker: the host user's own uid:gid.
# Either way the container keeps cap_drop ALL (see docker-compose.yml).
#
# When the host has $CREDENTIALS_DIRECTORY/anthropic_api_key, docker-compose.credentials.yml is
# added so the container can read it (read-only, at /run/credentials). When MORNING_BRIEF_LINK_DIR
# is set and holds both interests/ and flags/, docker-compose.link.yml is added so the brief can
# read flag files and write flags for a downstream triage tool. Otherwise nothing changes.
#
# Exit code is the pipeline container's exit code.

set -euo pipefail

cd "$(dirname "$0")/.."

if docker info --format '{{json .SecurityOptions}}' 2>/dev/null | grep -q 'name=rootless'; then
    uid=0 gid=0
else
    uid=$(id -u) gid=$(id -g)
fi

export MB_UID="${uid}" MB_GID="${gid}"
# The claude section writer's key (systemd LoadCredential=): mount it only when it exists.
overrides=()
if [[ -n "${CREDENTIALS_DIRECTORY:-}" && -f "${CREDENTIALS_DIRECTORY}/anthropic_api_key" ]]; then
    overrides+=(-f docker-compose.credentials.yml)
fi
# The directory shared with a downstream triage tool: mount it only when it is set up.
link_dir="${MORNING_BRIEF_LINK_DIR:-}"
if [[ -n "${link_dir}" && -d "${link_dir}/interests" && -d "${link_dir}/flags" ]]; then
    overrides+=(-f docker-compose.link.yml)
fi
compose_files=()
if [[ ${#overrides[@]} -gt 0 ]]; then
    compose_files=(-f docker-compose.yml "${overrides[@]}")
fi

docker compose ${compose_files[@]+"${compose_files[@]}"} up --build --abort-on-container-exit --exit-code-from morning-brief

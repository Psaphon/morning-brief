#!/usr/bin/env bash
# scripts/wait-for-network.sh — wait until DNS answers, up to a limit
#
# Run by morning-brief.service before anything that needs the network. A user unit
# cannot order itself after the system's network-online.target, and the timer is
# Persistent=, so a run missed while the host was off starts seconds after boot,
# before DNS is up (2026-12-21: git pull and the image build both failed).
#
# Exits 0 once every host resolves, 1 when the limit passes. The unit ignores the
# failure: the run then starts anyway and reports its own error.
#
# Environment:
#   MB_NET_HOSTS     hosts that must resolve (default: github.com registry-1.docker.io)
#   MB_NET_WAIT      limit in seconds (default 180)
#   MB_NET_INTERVAL  seconds between tries (default 3)

set -euo pipefail

read -r -a hosts <<<"${MB_NET_HOSTS:-github.com registry-1.docker.io}"
limit="${MB_NET_WAIT:-180}"
interval="${MB_NET_INTERVAL:-3}"

resolves() {
    local host
    for host in "${hosts[@]}"; do
        timeout 5 getent hosts "${host}" >/dev/null || return 1
    done
}

SECONDS=0
until resolves; do
    if ((SECONDS >= limit)); then
        echo "wait-for-network: no DNS after ${SECONDS}s (${hosts[*]})" >&2
        exit 1
    fi
    sleep "${interval}"
done
echo "wait-for-network: DNS ready after ${SECONDS}s"

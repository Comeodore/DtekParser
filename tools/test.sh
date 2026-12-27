#!/usr/bin/env bash
# Runs pytest on the working tree, uncommitted files included: here when the dependencies import, else in a
# throwaway dtek-service:latest container on the home server. Exits with pytest's status.
#
#   tools/test.sh [pytest argument ...]
set -euo pipefail

HOST=${DTEK_DEPLOY_HOST:-ubuntu}

cd "$(git rev-parse --show-toplevel)"

if python3 -c 'import pytest, pytest_asyncio, httpx, fastapi, uvicorn, asyncpg, playwright, aiohttp, telegram' \
        2>/dev/null; then
    exec python3 -m pytest "$@"
fi

args=""
[ $# -gt 0 ] && printf -v args ' %q' "$@"
# One line, so that any remote shell takes it quoted.
# shellcheck disable=SC2016  # expanded in the container
run='set -e; mkdir /tmp/src; cd /tmp/src; tar -xm'
run+='; pip install -q --no-cache-dir --disable-pip-version-check --root-user-action=ignore'
run+=' -r requirements-dev.txt -r requirements-reserve.txt >&2'
run+='; exec python -m pytest "$@"'

git ls-files -z -co --exclude-standard |
    while IFS= read -r -d '' f; do
        if [ -e "$f" ] || [ -L "$f" ]; then printf '%s\0' "$f"; fi
    done |
    COPYFILE_DISABLE=1 tar -c --null -T - |
    ssh "$HOST" "docker run --rm -i dtek-service:latest bash -c $(printf '%q' "$run") pytest$args"

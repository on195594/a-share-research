#!/usr/bin/env bash
# a-share-research weekly judgment scoring via ashare_schedule.py; silent when no mature sample changed.
set -euo pipefail
export PATH="${HOME}/.local/bin:${PATH}"
exec python3 "$(dirname "$0")/ashare_schedule.py" judgment_scoring

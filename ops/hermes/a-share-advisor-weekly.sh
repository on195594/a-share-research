#!/usr/bin/env bash
# a-share-research weekly digest via ashare_schedule.py.
set -euo pipefail
export PATH="${HOME}/.local/bin:${PATH}"
exec python3 "$(dirname "$0")/ashare_schedule.py" advisor_weekly

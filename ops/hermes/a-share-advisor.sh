#!/usr/bin/env bash
# a-share-research disclosure scan / weekly digest (ashare_schedule.py); silent when nothing to report.
set -euo pipefail
export PATH="${HOME}/.local/bin:${PATH}"
exec python3 "$(dirname "$0")/ashare_schedule.py" "advisor_${1:-scan}"

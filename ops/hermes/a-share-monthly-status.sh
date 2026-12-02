#!/usr/bin/env bash
# Monthly batch completion check via ashare_schedule.py.
set -euo pipefail
export PATH="${HOME}/.local/bin:${PATH}"
exec python3 "$(dirname "$0")/ashare_schedule.py" monthly_status

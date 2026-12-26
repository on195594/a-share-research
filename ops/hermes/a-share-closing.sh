#!/usr/bin/env bash
# Evening closing run via ashare_schedule.py: disclosures, evaluation, capital decision, one message.
set -euo pipefail
export PATH="${HOME}/.local/bin:${PATH}"
exec python3 "$(dirname "$0")/ashare_schedule.py" closing

#!/usr/bin/env python3
"""Submit the after-close capital decision through the scheduled ledger."""
from ashare_schedule import policy_main


if __name__ == '__main__':
    raise SystemExit(policy_main('capital_decide'))

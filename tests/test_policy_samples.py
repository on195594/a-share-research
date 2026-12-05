"""Replay the stored inputs of production policy_evaluations against their recorded outputs.

The samples hold the owner's real holdings, so they live in the private evidence
directory, never in this public repository.
"""
import gzip
import json
import os
from pathlib import Path

import pytest

from a_share_research.policy import daily_brief, evaluation, holdings_check, stop_alert


EVALUATE = {
    'policy.daily_brief': daily_brief.evaluate,
    'policy.holdings_check': holdings_check.evaluate,
    'policy.monitor': evaluation.evaluate,
    'policy.stop_alert': stop_alert.evaluate,
}
SOURCE = Path(os.environ.get('POLICY_SAMPLES', Path.home() / '.local/share/a-share-research-evaluations/policy-samples/policy-evaluations-20261120.json.gz'))
if not SOURCE.exists():
    pytest.skip(f'private policy samples not found: {SOURCE}', allow_module_level=True)
with gzip.open(SOURCE, 'rt', encoding='utf-8') as stream:
    SAMPLES = json.load(stream)


@pytest.mark.parametrize('sample', SAMPLES, ids=lambda row: f"{row['action']}-{row['id']}")
def test_policy_sample(sample):
    bundle = sample['input']
    result, expected = EVALUATE[sample['action']](bundle, bundle['risk_policy']), sample['result']
    if sample['action'] == 'policy.daily_brief':
        # The brief text is presentation (pinned in test_daily_brief); decisions and evidence stay exact.
        assert bool(result.pop('stdout')) == bool(expected.pop('stdout'))
    # Samples predate the concentration check (pinned in test_concentration) and valuation_framework
    # (test_monitor_snapshot); the rest stays exact.
    for snapshot, recorded in ((result, expected), (result.get('snapshot') or {}, expected.get('snapshot') or {})):
        if 'concentration' not in recorded.get('account', {}):
            snapshot.get('account', {}).pop('concentration', None)
        for holding, old in zip(snapshot.get('holdings', []), recorded.get('holdings', [])):
            if 'valuation_framework' not in old:
                assert holding.pop('valuation_framework') == holding['framework']
    assert result == expected

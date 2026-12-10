import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from roboport_runtime import grader
from roboport_runtime.assertions import STRATEGY_CREDIT, STRATEGY_CREDIT_EXPECTATION
from synthesize import from_accumulated


@pytest.mark.parametrize('credit', [None, 'Publishing created the recommendation.', STRATEGY_CREDIT])
def test_publishing_credit_is_a_mandatory_grading_check(tmp_path, monkeypatch, credit):
    strategy = {'job_id': 'fixture-1', 'priority': 3, 'fit_score': 0.7, 'verdict': 'tailor_first',
                'recommended_actions': ['Verify experience.'], 'reasoning_against': ['Experience is unverified.']}
    report = from_accumulated({'scout': {'id': 'fixture-1', 'title': 'Fixture'},
                               'technical': {'job_id': 'fixture-1', 'stack': {}},
                               'compliance': {'job_id': 'fixture-1', 'regulated_data': []}, 'strategy': strategy})
    match = report['ranked_matches'][0]
    assert match['match'] == strategy
    assert match.pop('strategy_attribution') == STRATEGY_CREDIT
    if credit is not None:
        match['strategy_attribution'] = credit
    (tmp_path / 'final_output.json').write_text(json.dumps(report), encoding='utf-8')

    # A unanimous model finding about the report cannot waive its missing credit.
    def always_support(**kwargs):
        kwargs['prompt_selected'](kwargs['user_prompt'])
        return {'results': [{'expectation_id': 0, 'finding': 'SUPPORTED',
                             'citations': [{'source': 'final_output', 'pointer': '/ranked_matches/0/match'}]}]}

    monkeypatch.setattr(grader, 'call_model_json', always_support)
    graded = grader.call_grader(['The recommendation is present.'], None, tmp_path)
    check = next(row for row in graded['results'] if row['expectation'] == STRATEGY_CREDIT_EXPECTATION)
    valid = credit == STRATEGY_CREDIT
    assert check['verdict'] == ('PASS' if valid else 'FAIL')
    assert check['blocker'] is True
    assert graded['blocker_failed'] is not valid
    assert graded['pass_rate'] == (1.0 if valid else 0.5)

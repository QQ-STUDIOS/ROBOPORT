import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import benchmark
from roboport_runtime.handoffs import audit_handoffs, receiving_receipt, verify_closeout


def test_live_runner_records_and_checks_every_supplied_source(monkeypatch, tmp_path):
    steps = [{'id': 'find', 'owner': 'discovery'}, {'id': 'assess', 'owner': 'strategy'},
             {'id': 'publish', 'owner': 'publishing'}]
    monkeypatch.setattr(benchmark, 'call_planner', lambda *args, **kwargs: {'steps': steps})

    def execute(step, accumulated, registry):
        return {'step_id': step['id'], 'status': 'ok', 'output': {'sources': list(accumulated)}}

    monkeypatch.setattr(benchmark, 'call_executor', execute)
    outcome, _ = benchmark.execute_run({'id': 1, 'prompt': 'fixture'}, tmp_path, {}, config={}, live=True, grade=False)
    assert outcome['status'] == 'ok'
    checks = json.loads((tmp_path / 'handoffs.json').read_text())
    assert checks['passed']
    assert [(row['source_step_id'], row['receiver_step_id']) for row in checks['checks']] == [
        ('find', 'assess'), ('find', 'publish'), ('assess', 'publish')]
    assert all(row['status'] == 'verified' for row in checks['checks'])


@pytest.mark.parametrize('alter, expected', [('missing', 'missing'), ('source', 'mismatched'),
                                              ('receiver', 'mismatched'), ('credit', 'mismatched')])
def test_closeout_never_accepts_absent_or_mismatched_credit(alter, expected):
    source = {'id': 'strategy', 'owner': 'application_strategist'}
    receiver = {'id': 'synth', 'owner': 'synthesizer'}
    saved = {source['id']: {'step_id': 'strategy', 'status': 'ok', 'output': {'verdict': 'tailor_first'}},
             receiver['id']: {'step_id': 'synth', 'status': 'ok', 'output': {'report': 'Tailor first'}}}
    receipt = receiving_receipt(receiver, saved['synth']['output'], {'strategy': saved['strategy']['output']},
                                {'strategy': source['owner']})
    assert audit_handoffs({'steps': [source, receiver]}, {**saved, 'synth': {**saved['synth'], 'handoff_receipt': receipt}})['passed']
    evidence = copy.deepcopy(saved)
    if alter != 'missing':
        evidence['synth']['handoff_receipt'] = receipt
    if alter == 'source':
        evidence['strategy']['output']['verdict'] = 'apply'
    if alter == 'receiver':
        evidence['synth']['output']['report'] = 'Apply'
    if alter == 'credit':
        receipt['sources'][0]['source_agent_id'] = 'scout'
    audit = audit_handoffs({'steps': [source, receiver]}, evidence)
    assert not audit['passed']
    assert audit['checks'][0]['status'] == expected


def test_closeout_corrects_a_receipt_once_without_reexecuting_agents(monkeypatch, tmp_path):
    steps = [{'id': 'find', 'owner': 'discovery'}, {'id': 'assess', 'owner': 'strategy'},
             {'id': 'publish', 'owner': 'publishing'}]
    executed = []
    monkeypatch.setattr(benchmark, 'call_planner', lambda *args, **kwargs: {'steps': steps})

    def execute(step, accumulated, registry):
        executed.append(step['id'])
        return {'step_id': step['id'], 'status': 'ok', 'output': {'sources': list(accumulated)}}

    run_one = benchmark.run_one

    def lose_receipt(*args, **kwargs):
        outcome = run_one(*args, **kwargs)
        path = tmp_path / 'steps' / 'publish.json'
        step = json.loads(path.read_text())
        del step['handoff_receipt']
        path.write_text(json.dumps(step))
        return outcome

    monkeypatch.setattr(benchmark, 'call_executor', execute)
    monkeypatch.setattr(benchmark, 'run_one', lose_receipt)
    outcome, _ = benchmark.execute_run({'id': 1, 'prompt': 'fixture'}, tmp_path, {}, config={}, live=True, grade=False)
    audit = json.loads((tmp_path / 'handoffs.json').read_text())
    assert outcome['status'] == 'ok' and audit['passed']
    assert executed == ['find', 'assess', 'publish']
    assert len(audit['repairs']) == 1
    assert audit['repairs'][0]['receiver_step_id'] == 'publish'
    assert len(audit['repairs'][0]['original_flags']) == 2
    assert 'handoff_receipt' not in json.loads((tmp_path / 'steps' / 'publish.json').read_text())


@pytest.mark.parametrize('changed', ['source', 'receiver', 'final', 'delivery'])
def test_repair_cannot_credit_changed_work_or_invent_a_delivery(changed):
    source = {'id': 'strategy', 'owner': 'application_strategist'}
    receiver = {'id': 'synth', 'owner': 'synthesizer'}
    original = {'recommendation': 'Tailor first'}
    final = {'recommendation': 'Tailor first'}
    artifacts = {'strategy': {'step_id': 'strategy', 'status': 'ok', 'output': original},
                 'synth': {'step_id': 'synth', 'status': 'ok', 'output': final}}
    deliveries = {'synth': receiving_receipt(receiver, final, {'strategy': original}, {'strategy': source['owner']})}
    if changed == 'source':
        artifacts['strategy']['output'] = {'recommendation': 'Apply'}
    elif changed == 'receiver':
        artifacts['synth']['output'] = final = {'recommendation': 'Apply'}
    elif changed == 'final':
        final = {'recommendation': 'Apply'}
    else:
        deliveries = None
    audit = verify_closeout({'steps': [source, receiver]}, artifacts, final, deliveries)
    assert not audit['passed'] and not audit['repairs'] and audit['issues']

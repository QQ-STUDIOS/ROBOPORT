"""Runtime receipts bind a receiving step to the exact upstream inputs it received."""
from __future__ import annotations

import hashlib
import json
import re


_UNCHECKED = object()
DELIVERIES_FILE = 'handoff_deliveries.json'


def output_digest(output):
    encoded = json.dumps(output, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def planned_steps(plan):
    steps = plan.get('steps') if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps:
        raise ValueError('Handoff verification requires a nonempty saved plan')
    owners = {}
    for step in steps:
        step_id = step.get('id') if isinstance(step, dict) else None
        owner = step.get('owner') if isinstance(step, dict) else None
        if (not isinstance(step_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', step_id)
                or step_id.casefold() in owners or not isinstance(owner, str) or not owner):
            raise ValueError('Handoff verification requires unique step IDs and owners')
        owners[step_id.casefold()] = owner
    return steps


def source_credits(prior_outputs, owners):
    return [{'source_step_id': source, 'source_agent_id': owners[source], 'source_output_sha256': output_digest(value)}
            for source, value in prior_outputs.items()]


def acknowledge_delivery(step, output, credits):
    return {
        'receiver_agent_id': step['owner'],
        'receiver_output_sha256': output_digest(output),
        'sources': credits,
    }


def receiving_receipt(step, output, prior_outputs, owners):
    return acknowledge_delivery(step, output, source_credits(prior_outputs, owners))


def saved_receipt_artifacts(directory, plan):
    artifacts = {}
    for step in planned_steps(plan):
        step_id = step['id']
        try:
            artifacts[step_id] = json.loads((directory / 'steps' / (step_id + '.json')).read_text(encoding='utf-8'))
        except FileNotFoundError:
            continue
    return artifacts


def audit_handoffs(plan, artifacts, final_output=_UNCHECKED):
    """Check each supplied prior output against the receiving step's saved receipt."""
    steps = planned_steps(plan)
    prior = []
    checks = []

    def saved_step(step_id):
        saved = artifacts.get(step_id)
        return saved if isinstance(saved, dict) else {}

    for receiver in steps:
        receiver_id = receiver['id']
        artifact = saved_step(receiver_id)
        receipt = artifact.get('handoff_receipt')
        receipt = receipt if isinstance(receipt, dict) else {}
        claimed = receipt.get('sources')
        claimed = claimed if isinstance(claimed, list) else []
        expected_ids = {step['id'] for step in prior}
        receiver_bound = (artifact.get('status') == 'ok' and 'output' in artifact and artifact.get('step_id') == receiver_id
                          and receipt.get('receiver_agent_id') == receiver['owner']
                          and receipt.get('receiver_output_sha256') == output_digest(artifact['output']))

        def record(source_id, source_agent, status, reason, sha256=None):
            checks.append({'source_step_id': source_id, 'source_agent_id': source_agent,
                           'receiver_step_id': receiver_id, 'receiver_agent_id': receiver['owner'],
                           'source_output_sha256': sha256, 'status': status, 'reason': reason})

        for source in prior:
            source_id = source['id']
            saved = saved_step(source_id)
            candidates = [claim for claim in claimed if isinstance(claim, dict) and claim.get('source_step_id') == source_id]
            if saved.get('status') != 'ok' or 'output' not in saved:
                record(source_id, source['owner'], 'missing', 'Source output is unavailable.')
            elif not candidates:
                record(source_id, source['owner'], 'missing', 'Receiving step has no credit for this source.')
            else:
                sha256 = output_digest(saved['output'])
                expected = {'source_step_id': source_id, 'source_agent_id': source['owner'], 'source_output_sha256': sha256}
                if saved.get('step_id') != source_id or not receiver_bound or candidates != [expected]:
                    record(source_id, source['owner'], 'mismatched', 'Source credit or receiving output does not match saved evidence.', sha256)
                else:
                    record(source_id, source['owner'], 'verified', 'Receiving credit matches the saved source output.', sha256)
        for claim in claimed:
            source_id = claim.get('source_step_id') if isinstance(claim, dict) else None
            if not isinstance(source_id, str) or source_id not in expected_ids:
                record(source_id if isinstance(source_id, str) else None, None, 'mismatched', 'Receipt credits an unexpected source.')
        prior.append(receiver)
    issues = []
    last = saved_step(steps[-1]['id'])
    if final_output is not _UNCHECKED and last.get('status') == 'ok' and (
        'output' not in last or output_digest(final_output) != output_digest(last['output'])
    ):
        issues.append('Final report is missing or does not match the last receiving step’s saved output.')
    return {'version': 1, 'passed': not issues and all(check['status'] == 'verified' for check in checks),
            'checks': checks, 'issues': issues}


def verify_closeout(plan, artifacts, final_output, deliveries):
    """Give each flagged receiver one receipt-only correction from recorded delivery."""
    initial = audit_handoffs(plan, artifacts, final_output)
    steps = planned_steps(plan)
    if not isinstance(deliveries, dict):
        return {**initial, 'passed': False, 'issues': [*initial['issues'], 'Recorded handoff deliveries are missing.'],
                'repairs': []}

    owners = {step['id']: step['owner'] for step in steps}
    prior = {}
    effective = dict(artifacts)
    issues = []
    repairs = []
    expected_receivers = {step['id'] for step in steps[1:]}
    if set(deliveries) - expected_receivers:
        issues.append('The delivery record names an unexpected receiving step.')
    for index, step in enumerate(steps):
        step_id = step['id']
        artifact = artifacts.get(step_id)
        valid = isinstance(artifact, dict) and artifact.get('step_id') == step_id and artifact.get('status') == 'ok' and 'output' in artifact
        if not valid:
            issues.append(f'{step_id}: saved step output is missing or invalid.')
            continue
        if index:
            delivered = deliveries.get(step_id)
            expected = receiving_receipt(step, artifact['output'], prior, owners)
            if len(prior) != index or delivered != expected:
                issues.append(f'{step_id}: saved inputs or output do not match the recorded delivery.')
            elif not initial['issues']:
                flagged = [check for check in initial['checks']
                           if check['receiver_step_id'] == step_id and check['status'] != 'verified']
                if flagged:
                    effective[step_id] = {**artifact, 'handoff_receipt': delivered}
                    repairs.append({'receiver_step_id': step_id, 'receiver_agent_id': step['owner'],
                                    'original_flags': flagged, 'receipt': delivered})
        prior[step_id] = artifact['output']

    rechecked = audit_handoffs(plan, effective, final_output) if repairs else initial
    return {**rechecked, 'passed': rechecked['passed'] and not issues,
            'issues': [*rechecked['issues'], *issues], 'repairs': repairs}

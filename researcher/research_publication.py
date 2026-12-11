"""Render and verify the ordinary report and its optional evidence document."""
from .contracts import ContractError, digest, encode


def seal(report):
    """Bind the one human report to the exact final evidence and interpretation."""
    from .diagnostic_export import sanitize

    clean = sanitize(report)
    clean['revision'] = digest(encode(clean, compact=True).encode())
    return clean


def render(report):
    scope = report['scope']
    state = report['state']
    outcomes = {
        'COMPLETE': 'Complete research interpretation',
        'COMPLETE_EMPTY': 'Complete assessment with no supported opportunity',
        'INCOMPLETE': 'Partial research coverage or interpretation',
        'INTERRUPTED': 'Research interrupted before completion',
        'FAILED': 'Research failed',
    }
    lines = ['# Market research', '', f"**{outcomes[state]}**", '',
             f"Evidence as of {report['as_of']}. Mode {report.get('mode', 'UNKNOWN')}.",
             f"Revision `{report['revision']}`.", '']
    if report.get('failure'):
        lines.extend([f"Reason `{report['failure']}`.", ''])
    lines.extend(['## Market context', ''])
    if report.get('market_context'):
        for note in report['market_context']:
            dated = f"Dated {note['accepted_as_of']}. " if note['freshness'] == 'DATED_CONTEXT' else ''
            lines.append(f"- {dated}{note['text']} Evidence `{', '.join(note['evidence_ids'])}`.")
    else:
        lines.append('No source-linked market assessment was submitted.')
    lines.extend(['', '## Prioritized findings', ''])
    for rank, finding in enumerate(report['findings'], start=1):
        trigger = finding['trigger']
        lines.extend([f"### {rank}. {finding['symbol']} · {finding['timeframe'].upper()}", '',
                      f"{finding['status'].title()} · {finding['maturity'].title()} · "
                      f"{finding['direction'].title()}. {finding['structure']}", '',
                      f"**Trigger.** {trigger}",
                      f"**Invalidation.** {finding['invalidation']}",
                      f"**Strongest rival.** {finding['rival']}",
                      f"**Uncertainty.** {finding['uncertainty']}"])
        if finding['freshness'] == 'DATED_CONTEXT':
            lines.append(f"**Dated context.** Last interpreted at {finding['accepted_as_of']}. "
                         "Current applicability is unknown.")
        scenario = finding['scenario']
        if scenario['status'] == 'CONDITIONAL_SCENARIO':
            lines.append(f"**Conditional magnitude.** {scenario['low']}–{scenario['high']} "
                         f"{scenario['units']}. {scenario['assumptions']}")
            lines.append(f"**Scenario method.** {scenario['low_multiple']}–{scenario['high_multiple']} "
                         f"times the measured historical range. Evidence `{scenario['basis']['evidence_id']}`.")
            count = scenario['horizon_bars']
            if count:
                lines.append(f"**Scenario horizon.** {count} {finding['timeframe'].upper()} bars after the trigger.")
            else:
                lines.append('**Timing.** Unknown.')
        else:
            lines.append('**Expected magnitude and timing.** Unknown.')
        room = finding['room']
        if room['status'] in ('ROOM_OBSERVED', 'ROOM_EXHAUSTED'):
            lines.append(f"**Remaining structural room.** {room['gross_room']} {room['units']} "
                         f"to the first preknown obstacle. Basis `{room['price_scope']}`.")
        else:
            lines.append('**Remaining structural room.** Unknown.')
        for fact in finding['facts']:
            lines.append(f"- {fact['field']} {fact['value']} {fact['units']} · "
                         f"{fact['symbol']} {fact['timeframe'].upper()} · "
                         f"evidence `{fact['evidence_id']}`.")
        if finding['support']:
            lines.append(f"**Supporting evidence.** `{', '.join(finding['support'])}`.")
        if finding['contradiction']:
            lines.append(f"**Contradicting evidence.** `{', '.join(finding['contradiction'])}`.")
        lines.append('')
    if not report['findings']:
        lines.extend([('No supported opportunity was established in the completed scope.'
                       if state == 'COMPLETE_EMPTY' else
                       'There is no final finding for the available scope. Research coverage is incomplete.'), ''])
    lines.extend(['## Coverage and evidence', ''])
    if scope.get('eligible_contracts') is not None:
        lines.append(f"Eligible contracts {scope['eligible_contracts']}. "
                     f"Selected closed histories {scope['selected_symbol_timeframes']}.")
    for tf, row in scope.get('price_coverage', {}).items():
        lines.append(f"- {tf.upper()} observed price precursors for {row['evaluated']} of {row['eligible']} contracts.")
    access = report.get('evidence_access', {})
    if access:
        lines.extend(['', f"{len(access['examined'])} evidence records were examined out of "
                           f"{len(access['available'])} available. "
                           f"{len(access['unexamined'])} remain unexamined."])
    questions = report.get('questions', [])
    if questions:
        answered = sum(q['status'] == 'ANSWERED' for q in questions)
        lines.append(f"Investigations answered {answered} of {len(questions)}.")
    if scope.get('source_faults'):
        lines.append('Source gaps are recorded in the evidence document.')
    lines.extend(['', 'Evidence IDs resolve in the JSON document for this revision. '
                  'Research carries no trade authorization.', ''])
    return '\n'.join(lines).encode()


def verify_delivery(*, host_readback, job_id, revision, expected_hash, owner_scope,
                    published_monotonic, deadline, boot_id):
    """Verify a trusted host observation of the owner-visible artifact.

    This interface accepts no CLI-written receipts. An approved host adapter
    must supply the observation and trustworthy same-boot clock binding.
    """
    if host_readback is None:
        return {'delivery_status': 'NOT_VERIFIED', 'delivery_reason': 'HOST_OWNER_READBACK_UNAVAILABLE'}
    try:
        receipt = host_readback(job_id, owner_scope)
        valid = (receipt['job_id'] == job_id and receipt['revision'] == revision
                 and receipt['owner_scope'] == owner_scope and bool(owner_scope)
                 and receipt['monotonic_boot_id'] == boot_id and bool(boot_id)
                 and type(receipt['observed_monotonic']) in (int, float)
                 and published_monotonic <= receipt['observed_monotonic'] <= deadline
                 and isinstance(receipt['artifact_bytes'], bytes)
                 and digest(receipt['artifact_bytes']) == expected_hash)
    except (ContractError, OSError, ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        return {'delivery_status': 'NOT_VERIFIED', 'delivery_reason': 'HOST_OWNER_READBACK_MISMATCH'}
    return {'delivery_status': 'VERIFIED', 'job_id': job_id, 'revision': revision,
            'artifact_sha256': expected_hash, 'observed_monotonic': receipt['observed_monotonic']}

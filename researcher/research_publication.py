"""Render and verify the ordinary report and its optional evidence document."""
from decimal import Decimal
from html import escape
import re

from .contracts import ContractError, digest, encode, utc


OUTCOMES = {
    'COMPLETE': ('COMPLETED', 'Complete research assessment'),
    'COMPLETE_EMPTY': ('COMPLETED', 'Complete assessment with no supported opportunity'),
    'INCOMPLETE': ('PARTIAL', 'Partial research coverage or interpretation'),
    'INTERRUPTED': ('PARTIAL', 'Research interrupted before completion'),
    'FAILED': ('FAILED', 'Research failed'),
}


def seal(report):
    """Bind the one human report to the exact final evidence and interpretation."""
    from .diagnostic_export import sanitize

    clean = sanitize(report)
    cited = dict.fromkeys(
        i for entry in [*clean.get('market_context', ()), *clean.get('findings', ()),
                        *clean.get('assessments', {}).values(), clean.get('external_context', {})]
        for i in entry.get('evidence_ids', ()))
    clean['evidence_labels'] = {i:f'E{n}' for n, i in enumerate(cited, 1)}
    clean['revision'] = digest(encode(clean, compact=True).encode())
    return clean


def _external_text(text):
    return re.sub(r'([\\\x60*_\[\]!|])', r'\\\1', escape(text, quote=False))


def render(report):
    scope = report['scope']
    state = report['state']
    labels = report.get('evidence_labels', {})

    def refs(ids):
        return ', '.join(labels.get(i, i[:12]) for i in ids)

    lines = ['# Market research', '', f"**{OUTCOMES[state][1]}**", '',
             f"Evidence as of {report['as_of']}. Mode {report.get('mode', 'UNKNOWN')}.",
             f"Revision `{report['revision']}`.", '']
    if type(report.get('research_duration_seconds')) in (float,int):
        lines.extend([f"Runner time through report preparation was {report['research_duration_seconds']:.1f} seconds.",
                      'Owner delivery time depends on a verified host receipt.', ''])
    if report.get('failure'):
        lines.extend([f"Run status detail `{report['failure']}`.", ''])
    scope_complete = scope.get('acquisition_complete')
    if scope_complete is True:
        lines.extend(['Quantitative acquisition completed for the verified scope.', ''])
    elif scope_complete is None and state == 'FAILED':
        lines.extend(['The report could not establish the final quantitative acquisition scope.', ''])
    if any(row.get('processing_status') == 'PARTIALLY_PROCESSED' for row in report.get('requests', ())):
        lines.extend(['The evidence document identifies the submission that was only partially processed.', ''])
    lines.extend(['## Executive market assessment', ''])
    for note in report.get('market_context', ()):
        cutoffs = sorted({(report['evidence'][i]['timeframe'], report['evidence'][i]['cutoff'])
                          for i in note['evidence_ids'] if i in report['evidence']
                          and report['evidence'][i]['cutoff']})
        cutoffs = ', '.join(f'{tf.upper()} {value}' for tf, value in cutoffs)
        dated = (f'Snapshot evidence at {cutoffs}. ' if cutoffs else 'Dated context. ')
        if note['freshness'] == 'CURRENT':
            dated = ''
        elif note['freshness'] == 'EVIDENCE_UNAVAILABLE':
            dated = 'Evidence availability could not be verified. ' + dated
        lines.append(f"- {dated}{note['text']} [{refs(note['evidence_ids'])}]")
    if not report.get('market_context'):
        lines.append('No source-linked market assessment was submitted.')
    external = report.get('external_context')
    if external:
        ids = external['evidence_ids']
        if ids:
            rows = [report['evidence'][key]['payload'] for key in ids]
            dates = [date for row in rows for date in [
                (row['event_at'] if row['event_kind'] != 'SCHEDULED' else None) or row['published_at']]
                     if date is not None]
            newest_retrieval = max((row['retrieved_at'] for row in rows), key=utc)
            newest_information = max(dates, key=utc, default='unknown')
            lines.append(f"- **External market context.** Researcher interpretation. "
                         f"{_external_text(external['executive'])} [{refs(ids)}] "
                         f"Latest cited event or original publication {newest_information}. "
                         f"Latest retrieval {newest_retrieval}.")
            notes = {'DATED': 'dated information', 'UNKNOWN': 'unknown event and publication dates',
                     'STALE_SCHEDULE': 'a schedule that needs reconfirmation',
                     'SCHEDULE_PASSED': 'a scheduled time that passed with outcome unconfirmed',
                     'NOT_YET_AVAILABLE': 'retrieval after the report clock'}
            statuses = {external['freshness'][key] for key in ids}
            gaps = ', '.join(note for status, note in notes.items() if status in statuses)
            if gaps:
                lines.append(f"  Cited context includes {gaps}.")
            event_labels = {'OCCURRED':'Occurred', 'SCHEDULED':'Scheduled', 'UNKNOWN':'Event date'}
            for key, row in zip(ids, rows, strict=True):
                publisher = _external_text(row['publisher'])
                url = escape(row['url'], quote=False)
                event = row['event_at'] or 'unknown'
                published = row['published_at'] or 'unknown'
                lines.append(f"  - [{publisher}](<{url}>) [{refs([key])}]. "
                             f"{event_labels[row['event_kind']]} {event}. "
                             f"Published {published}. Retrieved {row['retrieved_at']}.")
        elif external['status'] == 'NOT_SUBMITTED':
            state = ('The optional contribution was rejected.' if external['last_submission'] == 'REJECTED'
                     else 'No external context was submitted.')
            lines.append(f"- **External market context.** {state}")
        else:
            lines.append('- **External market context.** Unavailable.')
        if external.get('limitation'):
            lines.append(f"  {_external_text(external['limitation'])}")
        if ids and external['last_submission'] == 'REJECTED':
            lines.append('  A later contextual update could not be used.')
    if scope.get('eligible_contracts') is not None:
        lines.extend(['', f"Eligible contracts {scope['eligible_contracts']}. "
                      f"Selected closed histories {scope['selected_symbol_timeframes']}."])
    for tf, row in scope.get('price_coverage', {}).items():
        lines.append(f"- {tf.upper()} qualified broad observations for "
                     f"{row.get('qualified', row.get('evaluated', 0))} of {row['eligible']} eligible contracts. "
                     f"Closed cutoff {row.get('cutoff', 'unavailable')}.")
        exceptions = row.get('exceptions', {})
        unavailable = row.get('participation_unavailable_count', 0)
        if exceptions or unavailable:
            lines.append(f"  {len(exceptions)} contracts with coverage exceptions. "
                         f"Participation unavailable for {unavailable} contracts.")
    from .screening import closed_cutoff
    for tf, assessment in report.get('assessments', {}).items():
        dated = [f"{lane.upper()} {cutoff}" for lane,cutoffs in assessment.get('evidence_cutoffs',{}).items()
                 for cutoff in cutoffs if utc(cutoff)<utc(closed_cutoff(report['as_of'],lane))]
        time_note = f"Includes dated closed evidence at {', '.join(dated)}. " if dated else ''
        lines.append(f"- {tf.upper()} assessment. {time_note}{assessment['interpretation']} "
                     f"[{refs(assessment['evidence_ids'])}]")
    active, dated, rejected = [], [], []
    for finding in report['findings']:
        group = (rejected if finding['status'] in ('REJECTED','UNKNOWN') else
                 dated if finding['freshness'] != 'CURRENT' else active)
        group.append(finding)
    for title, group in (('Current opportunities', active), ('Dated and expired cases', dated),
                         ('Rejected or unresolved hypotheses', rejected)):
        if not group:
            continue
        lines.extend(['', f'## {title}', ''])
        for finding in group:
            method = f" · {finding['method']}" if finding['method'] else ''
            lines.extend([f"### {finding['symbol']} · {finding['timeframe'].upper()}{method}", '',
                          f"{finding['status'].title()} · {finding['maturity'].title()} · "
                          f"{finding['direction'].title()}. {finding['structure']}", '',
                          f"**Trigger.** {finding['trigger']}",
                          f"**Invalidation.** {finding['invalidation']}",
                          f"**Rival.** {finding['rival']}",
                          f"**Uncertainty.** {finding['uncertainty']}"])
            if finding['freshness'] != 'CURRENT':
                lines.append(f"**Last interpreted.** {finding['accepted_as_of']}. Current applicability is unknown.")
            scenario = finding['scenario']
            if scenario['status'] == 'CONDITIONAL_SCENARIO':
                basis = scenario['basis']
                lines.append(f"**Conditional magnitude.** {scenario['low']}–{scenario['high']} "
                             f"{scenario['units']}. {scenario['assumptions']} [{refs([basis['evidence_id']])}]")
                if scenario.get('rationale'):
                    lines.append(f"**Estimation basis.** {scenario['rationale']}")
                if scenario['horizon_bars']:
                    lines.append(f"**Scenario horizon.** {scenario['horizon_bars']} "
                                 f"{finding['timeframe'].upper()} bars after the trigger.")
                else:
                    lines.append('**Timing.** Unknown.')
            else:
                lines.append('**Expected magnitude and timing.** Unknown.')
            room = finding['room']
            if room['status'] in ('ROOM_OBSERVED', 'ROOM_EXHAUSTED'):
                percent = (f" ({Decimal(str(room['room_bps'])) / 100:.2f}%)" if 'room_bps' in room else '')
                cutoff = f" at {room['price_cutoff']}" if 'price_cutoff' in room else ''
                lines.append(f"**Remaining structural room.** {room['gross_room']} {room['units']}{percent} "
                             f"to the first opposing obstacle. "
                             f"Price scope `{room['price_scope']}`{cutoff} "
                             f"[{refs([finding['room_evidence_id']])}].")
            else:
                lines.append('**Remaining structural room.** Unknown.')
            for fact in finding['facts']:
                lines.append(f"- {fact['field']} {fact['value']} {fact['units']} · "
                             f"{fact['symbol']} {fact['timeframe'].upper()} · "
                             f"{fact.get('temporal_use', 'CURRENT').lower()} [{refs([fact['evidence_id']])}].")
            if finding['support']:
                lines.append(f"**Supporting evidence.** [{refs(finding['support'])}]")
            if finding['contradiction']:
                lines.append(f"**Contradicting evidence.** [{refs(finding['contradiction'])}]")
            lines.append('')
    if not active:
        lines.extend(['', ('No supported opportunity was established in the completed scope.'
                          if state == 'COMPLETE_EMPTY' else 'No current opportunity was finalized.'), ''])
    lines.extend(['', '## Open questions and evidence', ''])
    dispositions = report.get('question_dispositions', {})
    for q in report.get('questions', []):
        disposition = dispositions.get(q['question_id'])
        if disposition:
            lines.append(f"- {q['question']} {disposition['reason']} [{refs(disposition['evidence_ids'])}]")
        elif q['status'] != 'ANSWERED':
            lines.append(f"- {q['question']} Unanswered. `{q.get('reason','UNKNOWN')}`.")
    for gap in report.get('completion_gaps', []):
        lines.append(f"- `{gap}`.")
    if report.get('finalization_reason'):
        lines.append(f"- Researcher's reason for stopping. {report['finalization_reason']}")
    faults = scope.get('source_faults', ())
    for fault in faults:
        if fault.get('resolution') == 'EXACT_FROZEN_HISTORY_AVAILABLE':
            lines.append(f"- {fault['symbol']} {fault['timeframe'].upper()} had an acquisition fault. "
                         f"Verified history covers the frozen cutoff at {fault['recovered_cutoff']}.")
    if any(fault.get('resolution') != 'EXACT_FROZEN_HISTORY_AVAILABLE' for fault in faults):
        lines.append('The evidence document records remaining source and coverage gaps.')
    lines.extend(['', 'Evidence labels resolve to exact observations in the JSON document for this revision.', ''])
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

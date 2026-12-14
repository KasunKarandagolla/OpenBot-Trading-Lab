"""Bounded, cutoff-aware revalidation of an accepted final Shortlist.

The original Shortlist remains an immutable historical decision record.  When a
closed-bar cutoff advances after it was accepted, only candidates whose own
timeframe rolled are refreshed and submitted again.  A refreshed card is
rebuilt from the same frozen reference and new closed bars and is explicitly
marked TRIAL: the new closed-bar geometry is source-backed, but the original
remote causal-oracle match is not claimed at a cutoff it never observed.
"""
import time
from .candidate_review import boundary_card, conditional_research, review_card
from .contracts import ContractError, utc
from .numerics import validate_bars
from .observations import WIDTHS
from .research import Fact, fact_id
from .screening import closed_cutoff, safe_error
from .structures import boundary_events

REVALIDATION = 'REVALIDATION'
MAX_CANDIDATES = 20
FETCH_SECONDS = 60
_REFRESHABLE = frozenset({'15m', '1h'})


def rolled_cards(cards, *, as_of):
    """Return cards whose own timeframe closed cutoff differs from ``as_of``."""
    return [card for card in cards
            if utc(card.cutoff) != utc(closed_cutoff(as_of, card.timeframe))]


def _source_parts(source, bars, as_of):
    receipt = source.get('receipt') if isinstance(source, dict) else None
    received = (receipt or {}).get('received_at_utc') or source.get('received_at_utc')
    response_hash = (source.get('source_response_sha256') or
                     (receipt or {}).get('response_sha256'))
    if (not isinstance(received, str) or not isinstance(response_hash, str)
            or utc(received) < utc(bars[-1].end) or utc(received) > utc(as_of)):
        raise ContractError('REVALIDATION_SOURCE_TIME')
    return received, response_hash


def _bar_fact(member, bar, baseline):
    return Fact(bar.id, member, 'SELECTED_CLOSED_BAR', {'close': bar.close}, 'USDT_PER_BASE',
        bar.timeframe, bar.end, bar.end, bar.received_at, bar.received_at,
        'OFFICIAL_BINANCE_SELECTED', bar.source_hash, 'EXACT_REPORTED', True,
        'QUALIFIED', baseline.mode, 300*WIDTHS[bar.timeframe])


def refresh_cards(cards, *, as_of, facts, members, fetch, clock=None):
    """Refresh only rolled, non-formation cards with a new closed-bar tail.

    ``fetch(symbol, timeframe, cutoff)`` must return ``(bars, source)`` for the
    exact current cutoff.  Any unavailable or unsupported candidate is returned
    as unresolved and is never passed off as current.
    """
    refreshed = []
    records = []
    unresolved = {}
    started = time.monotonic()
    for card in cards:
        cutoff = closed_cutoff(as_of, card.timeframe)
        record = {'card_id': card.id, 'native_symbol': card.native_symbol,
                  'timeframe': card.timeframe, 'old_cutoff': card.cutoff,
                  'new_cutoff': cutoff, 'qualification_before': card.qualification}
        if utc(card.cutoff) == utc(cutoff):
            refreshed.append(card)
            records.append({**record, 'status': 'CURRENT', 'reason': None})
            continue
        if card.formation is not None:
            reason = 'FORMATION_CARD_REQUIRES_ORIGINAL_FORMALISM'
            unresolved[card.id] = reason
            records.append({**record, 'status': 'UNRESOLVED', 'reason': reason})
            continue
        if card.timeframe not in _REFRESHABLE:
            reason = 'TIMEFRAME_REFRESH_NOT_BOUNDED'
            unresolved[card.id] = reason
            records.append({**record, 'status': 'UNRESOLVED', 'reason': reason})
            continue
        if len(refreshed) >= MAX_CANDIDATES:
            reason = 'REVALIDATION_CANDIDATE_BUDGET'
            unresolved[card.id] = reason
            records.append({**record, 'status': 'UNRESOLVED', 'reason': reason})
            continue
        if time.monotonic() - started >= FETCH_SECONDS:
            reason = 'REVALIDATION_FETCH_DEADLINE'
            unresolved[card.id] = reason
            records.append({**record, 'status': 'UNRESOLVED', 'reason': reason})
            continue
        try:
            bars, source = fetch(card.native_symbol, card.timeframe, cutoff)
            validate_bars(bars, cutoff=cutoff, require_current=True)
            if (bars[0].native_symbol != card.native_symbol
                    or bars[0].timeframe != card.timeframe
                    or utc(bars[-1].end) != utc(cutoff)):
                raise ContractError('REVALIDATION_BAR_IDENTITY')
            observed_at = clock() if clock is not None else as_of
            if utc(observed_at) < utc(as_of):
                raise ContractError('REVALIDATION_CLOCK_REGRESSION')
            if utc(closed_cutoff(observed_at, card.timeframe)) != utc(cutoff):
                raise ContractError('REVALIDATION_CUTOFF_CHANGED_DURING_FETCH')
            received, response_hash = _source_parts(source, bars, observed_at)
            member = members[card.native_symbol]
            for bar in bars:
                facts.setdefault(bar.id, _bar_fact(member, bar, card))
            fid = fact_id(card.reference.id, cutoff, 'CAUSAL')
            facts[fid] = Fact(fid, member, 'CAUSAL_SEQUENCE', True, 'BOOLEAN',
                card.timeframe, cutoff, received, received, received,
                'TARGETED_CAUSAL_REVALIDATION', response_hash,
                'SYNCHRONIZED_REMOTE_RECONSTRUCTION', True, 'TRIAL', card.mode,
                2*WIDTHS[card.timeframe])
            result = boundary_events(card.reference, bars, as_of=observed_at)
            preserved = tuple(i for i in card.evidence_ids if i in facts
                              and facts[i].measurement != 'CAUSAL_SEQUENCE')
            new_card = boundary_card(card.reference, result, cutoff=cutoff,
                evidence_ids=(fid, *preserved), primary_family=card.primary_family,
                origins=card.origins, qualification='TRIAL', mode=card.mode)
            refreshed.append(new_card)
            records.append({**record, 'status': 'REFRESHED',
                'refreshed_card_id': new_card.id, 'bars': len(bars),
                'source_response_sha256': response_hash,
                'source_received_at_utc': received,
                'qualification_after': new_card.qualification,
                'reason': 'CURRENT_CLOSED_BARS_WITH_TRIAL_CAUSAL_QUALIFICATION'})
        except (ContractError, KeyError, TypeError, ValueError, IndexError, OSError) as error:
            reason = safe_error(error)
            unresolved[card.id] = reason
            records.append({**record, 'status': 'UNRESOLVED', 'reason': reason})
    return refreshed, records, unresolved


def revalidate_shortlist(research, cards, reviews, decisions, facts, references, *,
                         as_of, mode, context, config, fetch, members, clock=None):
    """Run the bounded revalidation stage when supplied cards rolled.

    Returns a result dictionary.  ``decisions``/``reviews``/``conditional`` are
    the combined final records only when the revalidation request was accepted;
    otherwise they are None and the caller must keep the original Shortlist as
    historical output.
    """
    from .ai_core import FINAL, REVALIDATION

    supplied = set(research.status['stages'].get(FINAL, {}).get('supplied_ids', ()))
    by_id = {card.id: card for card in cards}
    affected = [by_id[cid] for cid in sorted(supplied) if cid in by_id
                and utc(by_id[cid].cutoff) != utc(closed_cutoff(as_of, by_id[cid].timeframe))]
    missing_cards = sorted(supplied - set(by_id))
    if not affected and not missing_cards:
        return {'required': False, 'status': 'NOT_REQUIRED', 'reason': None,
                'affected_card_ids': [], 'records': [], 'unresolved': {},
                'refreshed': {}, 'decisions': None, 'reviews': None,
                'conditional': None, 'valid_card_ids': None,
                'revalidation_decisions': None, 'stage': None, 'as_of': as_of}
    refreshed_cards, records, unresolved = refresh_cards(affected, as_of=as_of,
        facts=facts, members=members, fetch=fetch, clock=clock)
    refreshed_at = clock() if clock is not None else as_of
    clock_ok = utc(refreshed_at) >= utc(as_of)
    if not clock_ok:
        for record in records:
            if record.get('refreshed_card_id'):
                unresolved[record['card_id']] = 'REVALIDATION_CLOCK_REGRESSION'
        refreshed_cards = []
    else:
        old_by_new = {record['refreshed_card_id']: record['card_id']
                      for record in records if record.get('refreshed_card_id')}
        kept = []
        for card in refreshed_cards:
            if utc(card.cutoff) != utc(closed_cutoff(refreshed_at, card.timeframe)):
                unresolved[old_by_new[card.id]] = 'REVALIDATION_CUTOFF_CHANGED_DURING_FETCH'
            else:
                kept.append(card)
        refreshed_cards = kept
        as_of = refreshed_at
    for cid in missing_cards:
        unresolved[cid] = 'ORIGINAL_SHORTLIST_CARD_NOT_AVAILABLE'
    if not refreshed_cards:
        affected_ids = {card.id for card in affected}
        original_at = research.status['stages'].get(FINAL, {}).get('request_evidence_as_of_utc')
        age = (utc(as_of) - utc(original_at)).total_seconds() if isinstance(original_at, str) else None
        original_fresh = clock_ok and age is not None and 0 <= age <= research.limits.freshness_seconds
        unaffected = []
        for row in decisions:
            cid = row['id']
            if cid in supplied and cid not in affected_ids and cid in by_id:
                card = by_id[cid]
                if original_fresh and utc(card.cutoff) == utc(closed_cutoff(as_of, card.timeframe)):
                    unaffected.append(row)
                else:
                    unresolved[cid] = 'ORIGINAL_DECISION_OUTSIDE_FRESHNESS_WINDOW'
        if unaffected:
            ids = {row['id'] for row in unaffected}
            current_cards = [by_id[cid] for cid in sorted(ids)]
            current_reviews = [review_card(card, facts,
                [r for r in references if r.native_symbol == card.native_symbol], as_of=as_of)
                for card in current_cards]
            current_conditional, _ = conditional_research(current_reviews, current_cards,
                facts, references, as_of=as_of)
            return {'required': True, 'status': 'PARTIAL',
                    'reason': 'REVALIDATION_PARTIAL_EVIDENCE_UNAVAILABLE',
                    'affected_card_ids': [card.id for card in affected],
                    'records': records, 'unresolved': unresolved, 'refreshed': {},
                    'decisions': unaffected, 'reviews': current_reviews,
                    'conditional': current_conditional, 'valid_card_ids': ids, 'revalidation_decisions': None,
                    'stage': None, 'as_of': as_of}
        return {'required': True, 'status': 'INCOMPLETE',
                'reason': 'REVALIDATION_EVIDENCE_UNAVAILABLE',
                'affected_card_ids': [card.id for card in affected],
                'records': records, 'unresolved': unresolved, 'refreshed': {},
                'decisions': None, 'reviews': None, 'conditional': None,
                'valid_card_ids': None, 'revalidation_decisions': None,
                'stage': None, 'as_of': as_of}
    refreshed_reviews = [review_card(card, facts,
        [r for r in references if r.native_symbol == card.native_symbol], as_of=as_of)
        for card in refreshed_cards]
    refreshed_conditional, _ = conditional_research(refreshed_reviews, refreshed_cards,
        facts, references, as_of=as_of)
    revalidation_decisions = research.revalidate(refreshed_cards, refreshed_reviews, facts,
        at=as_of, mode=mode, context=context, config=config,
        conditional=refreshed_conditional)
    stage = research.status['stages'].get(REVALIDATION, {})
    if revalidation_decisions is None:
        return {'required': True, 'status': 'INCOMPLETE',
                'reason': stage.get('reason') or 'REVALIDATION_NOT_ACCEPTED',
                'affected_card_ids': [card.id for card in affected],
                'records': records, 'unresolved': unresolved, 'refreshed': {},
                'decisions': None, 'reviews': None, 'conditional': None,
                'valid_card_ids': None, 'revalidation_decisions': None,
                'stage': stage, 'as_of': as_of}
    accepted_as_of = clock() if clock is not None else as_of
    old_by_new = {record['refreshed_card_id']: record['card_id']
                  for record in records if record.get('refreshed_card_id')}
    rolled_again = [card for card in refreshed_cards
                    if utc(card.cutoff) != utc(closed_cutoff(accepted_as_of, card.timeframe))]
    for card in rolled_again:
        unresolved[old_by_new[card.id]] = 'CUTOFF_ROLLED_DURING_REVALIDATION'
    def fresh_at(when):
        if not isinstance(when, str):
            return False
        age = (utc(accepted_as_of) - utc(when)).total_seconds()
        return 0 <= age <= research.limits.freshness_seconds

    original_fresh = fresh_at(research.status['stages'].get(FINAL, {}).get('request_evidence_as_of_utc'))
    refreshed_fresh = fresh_at(stage.get('request_evidence_as_of_utc') or as_of)
    sent = set(stage.get('supplied_ids', ()))
    invalid_new_ids = set()
    for new_id in sorted(set(old_by_new) - sent):
        unresolved[old_by_new[new_id]] = 'REVALIDATION_INPUT_TRUNCATED'
        invalid_new_ids.add(new_id)
    accepted_ids = {row['id'] for row in revalidation_decisions}
    for card in refreshed_cards:
        if card.id not in accepted_ids:
            unresolved[old_by_new[card.id]] = 'REVALIDATION_ROW_NOT_ACCEPTED'
            invalid_new_ids.add(card.id)
    invalid_new_ids.update(card.id for card in rolled_again)
    if not refreshed_fresh:
        for card in refreshed_cards:
            invalid_new_ids.add(card.id)
            unresolved[old_by_new[card.id]] = 'REVALIDATION_OUTSIDE_FRESHNESS_WINDOW'
    affected_ids = {card.id for card in affected}
    if not original_fresh:
        for row in decisions:
            if row['id'] not in affected_ids and row['id'] in supplied:
                unresolved[row['id']] = 'ORIGINAL_DECISION_OUTSIDE_FRESHNESS_WINDOW'
    unaffected_decisions = [row for row in decisions if row['id'] not in affected_ids
                            and row['id'] in supplied and original_fresh]
    revalidated_decisions = [row for row in revalidation_decisions
                             if row['id'] not in invalid_new_ids]
    combined = [*unaffected_decisions, *revalidated_decisions]
    combined_ids = {row['id'] for row in combined}
    valid_ids = set(combined_ids)
    if not combined and unresolved:
        return {'required': True, 'status': 'INCOMPLETE',
                'reason': 'REVALIDATION_NO_CURRENT_DECISIONS',
                'affected_card_ids': [card.id for card in affected],
                'records': records, 'unresolved': unresolved, 'refreshed': {},
                'decisions': None, 'reviews': None, 'conditional': None,
                'valid_card_ids': None, 'revalidation_decisions': revalidation_decisions,
                'stage': stage, 'as_of': accepted_as_of}
    current_cards = ([by_id[row['id']] for row in unaffected_decisions] +
                     [card for card in refreshed_cards if card.id in combined_ids])
    final_reviews = [review_card(card, facts,
        [r for r in references if r.native_symbol == card.native_symbol], as_of=accepted_as_of)
        for card in current_cards]
    final_conditional, _ = conditional_research(final_reviews, current_cards, facts, references,
        as_of=accepted_as_of)
    status = 'COMPLETE' if not unresolved else 'PARTIAL'
    reason = None
    if unresolved:
        reason = ('REVALIDATION_PARTIAL_EVIDENCE_UNAVAILABLE: '
                  + ', '.join(f'{cid}={code}' for cid, code in sorted(unresolved.items())))
    changed = {record['card_id']: record['refreshed_card_id']
               for record in records if record.get('refreshed_card_id')}
    return {'required': True, 'status': status, 'reason': reason,
            'affected_card_ids': [card.id for card in affected],
            'records': records, 'unresolved': unresolved, 'refreshed': changed,
            'decisions': combined, 'reviews': final_reviews,
            'conditional': final_conditional, 'valid_card_ids': valid_ids,
            'revalidation_decisions': revalidation_decisions, 'stage': stage,
            'as_of': accepted_as_of}


def changed_research_dependencies(finding, evidence, as_of):
    """Resolve material dependency cutoffs and expiries without changing evidence."""
    seen = set()
    affected = {}
    dated = set(finding.get('historical', ())) | set(finding.get('analytical_historical_ids', ()))
    pending = [(i, i in dated) for i in finding['evidence_ids']]
    while pending:
        eid, historical = pending.pop()
        if (eid, historical) in seen:
            continue
        seen.add((eid, historical))
        row = evidence.get(eid)
        if row is None:
            scope = (finding.get('symbol', ''), finding.get('timeframe', 'UNKNOWN'), as_of)
            item = affected.setdefault(scope, {'symbol': scope[0], 'timeframe': scope[1],
                                               'required_cutoff': None, 'dependencies': []})
            item['dependencies'].append({'id':eid, 'reason':'MATERIAL_DEPENDENCY_UNAVAILABLE',
                                         'missing_evidence_ids':[eid]})
            continue
        symbol, tf, cutoff = (row[k] for k in ('symbol', 'timeframe', 'cutoff'))
        current = closed_cutoff(as_of, tf) if tf in WIDTHS else None
        expired = row['valid_until'] is not None and utc(as_of) > utc(row['valid_until'])
        rolled = cutoff is not None and current is not None and utc(cutoff) < utc(current)
        # A historical label describes use of this direct citation. It never
        # hides an invalid or missing input, or applies to a current parent.
        missing = [i for i in row['depends_on'] if i not in evidence]
        unavailable = row.get('qualification') in {'UNAVAILABLE', 'INVALIDATED'}
        future = ((row.get('available_at') is not None and utc(row['available_at']) > utc(as_of))
                  or (cutoff is not None and current is not None and utc(cutoff) > utc(current)))
        if missing or unavailable or future or not historical and (expired or rolled):
            route = row.get('point_route')
            scope = (symbol, tf, route or current or as_of)
            item = affected.setdefault(scope, {'symbol': symbol, 'timeframe': tf,
                                               'required_cutoff': current, 'dependencies': []})
            reason = ('MATERIAL_DEPENDENCY_UNAVAILABLE' if missing or unavailable else
                      'EVIDENCE_NOT_YET_AVAILABLE' if future else
                      'VALIDITY_EXPIRED' if expired else 'CLOSED_INTERVAL_ROLLED')
            item['dependencies'].append({'id': eid, 'prior_cutoff': cutoff, 'reason': reason,
                                         'missing_evidence_ids': missing})
        # Constituents attest to the aggregate's original observation cutoff.
        # Direct citations to the same rows still have their own freshness.
        snapshot = historical or row['kind'] == 'BROAD_DISTRIBUTION'
        anchors = (set(row['payload'].get('historical_dependencies', ()))
                   if row['kind'] == 'HISTORY_CALCULATION' and
                   row['payload'].get('calculation') == 'CUTOFF_REFRESH'
                   or row['kind'] == 'CANDIDATE' and row['payload'].get('assessment') == 'ROOM_ONLY'
                   else set())
        pending.extend((i, snapshot or i in anchors) for i in row['depends_on'] if i in evidence)

    # A material expired quote can change room while the last closed bar stays the same.
    quote_symbols = {symbol for symbol, tf, route in affected if tf == 'CURRENT' and route == 'BOOK'}
    if quote_symbols:
        for eid in finding['evidence_ids']:
            row = evidence.get(eid)
            if (eid in dated or not row or row['kind'] != 'STRUCTURAL_ROOM'
                    or row['qualification'] != 'QUALIFIED' or row['symbol'] not in quote_symbols):
                continue
            cutoff = closed_cutoff(as_of, row['timeframe'])
            scope = (row['symbol'], row['timeframe'], cutoff)
            item = affected.setdefault(scope, {'symbol':scope[0], 'timeframe':scope[1],
                                               'required_cutoff':cutoff, 'dependencies':[]})
            item['dependencies'].append({'id':eid, 'prior_cutoff':row['cutoff'],
                                         'reason':'ROOM_POINT_EXPIRED', 'missing_evidence_ids':[]})
    return affected

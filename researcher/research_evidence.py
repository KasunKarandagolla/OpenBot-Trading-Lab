"""Project scanner observations and broker exact read-only research inquiries."""
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from .contracts import ContractError, utc
from .engine_capabilities import analyze_selected
from .numerics import validate_bars
from .observations import WIDTHS
from .query_planner import Query, QueryPlanner, Question
from .research import Fact, fact_id
from .research_loop import EvidenceIndex, require
from .screening import closed_cutoff, safe_error


def _number(value, units):
    return {'value': value, 'units': units}


class ResearchEvidence:
    def __init__(self, report, *, members, facts, cards, references, histories, api, client, sources,
                 live_scope, clock, config, quarantined, supplemental=(), pulse=()):
        self.report = report
        self.members = members
        self.facts = facts
        self.cards = cards
        self.references = references
        self.histories = dict(histories)
        self.windows = {}
        self.api = api
        self.client = client
        self.live_scope = live_scope
        self.sources = sources
        self.clock = clock
        self.config = config
        self.quarantined = quarantined
        self.index = EvidenceIndex()
        self.nominations = {(row['native_symbol'], row['timeframe']) for row in report['nominations']}
        # The existing source broker enforces the actual physical request and
        # sample caps, including retry cost. There is no per-case allocation.
        capacity = getattr(api.http, 'remaining', None)
        if capacity is None:
            capacity = getattr(api, 'max_sample_calls', 0) - getattr(api, 'sample_calls', 0)
        self.planner = QueryPlanner(budgets={'broad': 0, 'targeted': max(0, capacity),
                                            'exception': 0, 'watch': 0})
        self.answers = {}
        self.context = [self.index.add('CONTEXT', '', 'MARKET', None, claim,
                                       dependencies=claim['evidence_ids'])
                        for claim in report.get('context', {}).get('claims', ())]
        for name, member in sorted(members.items()):
            self.index.add('INSTRUMENT', name, 'MARKET', None,
                           {'identity': asdict(member), 'quarantined': name in quarantined})
        for pack in report['packs']:
            tf = pack['timeframe']
            for symbol, row in pack['measurements'].items():
                scalar_ids = []
                for field, value in row['values'].items():
                    scope = row['fields'][field]
                    units = scope.get('units') or pack['column_units'].get(field)
                    numbers = {field: _number(value, units)} if value is not None and units else {}
                    scalar_ids.append(self.index.add('SCALAR', symbol, tf, report['frozen_cutoffs'][tf],
                        {'measurement': field, 'value': value, 'scope': scope},
                        evidence_id=scope.get('id'), numbers=numbers, nominated=(symbol, tf) in self.nominations))
                self.index.add('BROAD_SCOPE', symbol, tf, report['frozen_cutoffs'][tf],
                    {'available_fields': sorted(row['values']), 'received_at': row['received_at'],
                     'orientation': {k: row['values'][k] for k in
                       ('close','quiet_percentile','progress16','width16','quote_rvol32') if k in row['values']}},
                    dependencies=scalar_ids, nominated=(symbol, tf) in self.nominations)
        for pack_id, observation in supplemental:
            name = observation['instrument']['native_symbol']
            tf = observation['timeframe']
            field = observation['measurement_id']
            value = observation['value']
            numbers = {field: _number(value, observation['units'])} if (
                value is not None and observation.get('complete') is True) else {}
            self.index.add('SCALAR', name, tf, observation['window_end_utc'],
                {**observation, 'registered_pack':pack_id}, evidence_id=observation['id'],
                numbers=numbers, nominated=(name, tf) in self.nominations)
        for row in report['nominations']:
            self.index.add('NOMINATION', row['native_symbol'], row['timeframe'], row['cutoff'], row,
                           dependencies=[i for i in row['evidence_ids'] if i in self.index.items],
                           nominated=True)
        for batch in pulse:
            for row in batch['observations']:
                self.index.add('POINT_OBSERVATION', row['native_symbol'], 'CURRENT',
                               row['source_time_utc'], row,
                               valid_until=(utc(row['source_time_utc'])+timedelta(seconds=30)).isoformat())
        for pack in report['causal_packs']:
            tf = pack['timeframe']
            for symbol, values in pack.get('positive_observations', {}).items():
                self.index.add('NOMINATION', symbol, tf, report['frozen_cutoffs'][tf],
                               {'observations': values, 'qualification': pack['qualification']},
                               nominated=True)
        for ref in references:
            self._reference(ref)
        for (symbol, tf), (bars, source) in histories.items():
            self._history(symbol, tf, bars, source)
        for f in (*facts.values(), *getattr(self.sources, 'method_observations', {}).values()):
            self._fact(f)
        for row in report['selected_research']:
            self._methods(row['native_symbol'], row['timeframe'],
                          row['source']['cutoff'], row['analytical_engine'],
                          row['source'], histories)
        for card in cards:
            self._card(card, clock())

    def _fact(self, fact):
        if fact.id in self.index.items:
            return fact.id
        payload = {k: v for k, v in vars(fact).items() if k != 'instrument'}
        if fact.measurement == 'SELECTED_CLOSED_BAR':
            return fact.id  # The richer immutable closed bar is already indexed.
        numbers = {}
        if (type(fact.value) in (int, float, Decimal) and fact.complete
                and fact.verdict == 'SUPPORTED' and fact.qualification == 'QUALIFIED'
                and not fact.source_id.startswith('DECLARED_RESEARCH_SCENARIO:')):
            numbers[fact.measurement] = _number(fact.value, fact.units)
        expiry = (utc(fact.window_end) + timedelta(seconds=fact.max_age_seconds)).isoformat()
        current = (fact.timeframe == 'CURRENT' or
                   fact.measurement in ('BENCHMARK_STRUCTURE', 'CLOSED_LOG_RETURN_16'))
        return self.index.add('FACT', fact.instrument.native_symbol, fact.timeframe,
                              fact.window_end if current else None,
                              payload, evidence_id=fact.id, numbers=numbers, valid_until=expiry)

    def _reference(self, ref):
        if ref.id not in self.index.items:
            self.index.add('REFERENCE', ref.native_symbol, ref.timeframe, None, asdict(ref),
                           evidence_id=ref.id, valid_until=ref.valid_until,
                           dependencies=(*ref.source_ids, *ref.dependency_ids))
        return ref.id

    def _history(self, symbol, tf, bars, source):
        ids = []
        for bar in bars:
            if bar.id in self.index.items:
                # The content-derived Bar ID excludes receipt time. Preserve
                # first observed provenance and record later receipts on History.
                ids.append(bar.id)
                continue
            units = {'open': 'USDT_PER_BASE', 'high': 'USDT_PER_BASE', 'low': 'USDT_PER_BASE',
                     'close': 'USDT_PER_BASE', 'base_volume': 'BASE', 'quote_volume': 'USDT',
                     'buy_base': 'BASE', 'buy_quote': 'USDT', 'trades': 'COUNT'}
            ids.append(self.index.add('HISTORICAL_BAR', symbol, tf, None,
                {**asdict(bar), 'end': bar.end}, evidence_id=bar.id,
                numbers={key: _number(getattr(bar, key), unit) for key, unit in units.items()}))
        numbers = {'close': _number(bars[-1].close, 'USDT_PER_BASE')}
        return self.index.add('HISTORY', symbol, tf, bars[-1].end,
                              {'source': source, 'window_start_ms': bars[0].open_ms,
                               'window_end': bars[-1].end, 'last_close': bars[-1].close}, numbers=numbers, dependencies=ids,
                              nominated=(symbol, tf) in self.nominations)

    def _methods(self, symbol, tf, cutoff, engine, source, histories):
        observed_at = self.clock()
        ids = []
        for kind, entries in (('methods', engine['methods']), ('families', engine['families']),
                              ('shadow', engine['shadow_methods'])):
            qualified = self.sources.qualified(symbol, tf, cutoff, field=kind, as_of=observed_at) \
                if kind != 'shadow' else ()
            for entry in entries:
                method = entry.get('method_id') or entry.get('family') or entry.get('method') or entry.get('id')
                refs = []
                if entry.get('reference_id') in self.index.items:
                    refs.append(entry['reference_id'])
                entry_info = {'method': method, 'status': entry.get('status', entry.get('state')), 'result': entry,
                              'source_response_sha256': source['source_response_sha256'],
                              'qualification': 'QUALIFIED_SOURCE_SCOPE' if method in qualified else 'TRIAL'}
                # Exact evaluation dependencies include a separately scoped
                # benchmark series when the reducer was actually given one.
                if method in ('M29', 'F8'):
                    bench_name = 'ETHUSDT' if symbol == 'BTCUSDT' else 'BTCUSDT'
                    bench = histories.get((bench_name, tf))
                    if bench and utc(bench[0][-1].end) == utc(cutoff):
                        refs.append(self._history(bench_name, tf, *bench))
                ids.append(self.index.add('METHOD', symbol, tf, cutoff, entry_info,
                                          dependencies=refs, nominated=(symbol, tf) in self.nominations))
        return ids

    def _card(self, card, as_of):
        from .candidate_review import remaining_room
        ref = self._reference(card.reference)
        own = [self._fact(self.facts[i]) for i in card.evidence_ids if i in self.facts]
        event_ids = []
        for event in card.events:
            if event['id'] not in self.index.items:
                self.index.add('EVENT', card.native_symbol, card.timeframe, None, event,
                               evidence_id=event['id'], dependencies=event['source_ids'])
            event_ids.append(event['id'])
        presentation = {k: v for k, v in vars(card).items()
                        if k not in ('reference', 'events', 'evidence_ids', 'id')}
        cid = self.index.add('CANDIDATE', card.native_symbol, card.timeframe, card.cutoff,
                             {**presentation, 'reference_id': ref, 'event_ids': event_ids},
                             evidence_id=card.id, dependencies=(ref, *event_ids),
                             valid_until=card.reference.valid_until, nominated=True)
        room = remaining_room(card, self.facts, self.references, as_of=as_of)
        room_deps = [i for i in room.get('evidence_ids', []) if i in self.index.items]
        if room.get('first_obstacle_id') in self.index.items:
            room_deps.append(room['first_obstacle_id'])
        if room['status'] in ('ROOM_OBSERVED', 'ROOM_EXHAUSTED'):
            numbers = {'gross_room': _number(room['gross_room'], room['units'])}
        else:
            numbers = {}
        rid = self.index.add('STRUCTURAL_ROOM', card.native_symbol, card.timeframe, card.cutoff,
                             {'candidate_id': cid, **room}, numbers=numbers,
                             dependencies=(cid, *room_deps), valid_until=card.reference.valid_until)
        return [cid, rid, *[i for i in own if i in self.index.items]]

    def _load(self, symbol, tf, start, end, remaining):
        previous = self.histories.get((symbol, tf))
        if previous:
            bars, source = previous
            subset = [b for b in bars if utc(start).timestamp() * 1000 <= b.open_ms
                      and utc(b.end) <= utc(end)]
            if subset and subset[0].open_ms == utc(start).timestamp() * 1000 and utc(subset[-1].end) == utc(end):
                return subset, source
        require(remaining() > 0, 'RESEARCH_SOURCE_TIME_BUDGET')
        count = int((utc(end) - utc(start)).total_seconds() / WIDTHS[tf])
        member = self.members[symbol]
        query = Query('OFFICIAL_CLOSED_HISTORY', 'binance_klines', symbol, member.venue,
                      tf, start, end, 'RESEARCH_HISTORY', 'CLOSED_BARS', 'targeted',
                      1, 0, 0, True, True, True, True)
        plan_scope = SimpleNamespace(id=query.key, native_symbol=symbol, venue=member.venue,
                                     timeframe=tf, cutoff=end, window_start=start, material_hash=query.key)
        def read(q):
            bars, source = self.api.klines(member, timeframe=tf, cutoff=end, bars=count)
            validate_bars(bars, cutoff=end, require_current=True)
            receipt = source['receipt']
            require(bars[0].native_symbol == symbol and bars[0].timeframe == tf
                    and source['native_symbol'] == symbol and source['timeframe'] == tf
                    and utc(source['cutoff']) == utc(end) and len(bars) == count
                    and bars[0].open_ms == utc(q.start).timestamp() * 1000 and
                    source['source_response_sha256'] == receipt['response_sha256'],
                    'INSUFFICIENT_HISTORY')
            got = receipt['received_at_utc']
            return Fact(fact_id(q.key, receipt['response_sha256']), member, q.fact, (bars, source),
                        q.units, tf, end, got, got, got, q.source_id, receipt['response_sha256'],
                        'EXACT_REPORTED', True, 'QUALIFIED', self.report['mode'], 86400 * 36500)

        when = self.clock()
        answers, plans = self.planner.investigate(plan_scope,
            [Question(query.fact, 0, query.units, ('RETAIN', 'REVISE'))], [query],
            {}, as_of=when, adapters={(query.source_id, query.operation): read},
            max_steps=1, answer_clock=self.clock)
        if not answers:
            last = self.planner.audit[-1] if self.planner.audit else {}
            raise ContractError(last.get('reason') or plans[0]['status'])
        return next(iter(answers.values())).value

    def investigate(self, raw, index, *, remaining):
        required = {'id', 'operation', 'symbol', 'timeframe', 'start', 'end', 'question', 'changes'}
        require(isinstance(raw, dict) and required <= set(raw) <= required | {'method', 'essential'}
                and type(raw.get('essential', True)) is bool and
                all(isinstance(raw[k], str) and raw[k].strip() for k in required - {'changes'})
                and isinstance(raw['changes'], list)
                and all(isinstance(v, str) and v.strip() for v in raw['changes'])
                and len(set(raw['changes'])) >= 2, 'RESEARCH_QUESTION_CONTRACT')
        n, tf, start, end = (raw[k] for k in ('symbol', 'timeframe', 'start', 'end'))
        operation, method = raw['operation'], raw.get('method')
        require(n in self.members and n not in self.quarantined and tf in WIDTHS,
                'RESEARCH_QUESTION_SCOPE')
        before, until, now = utc(start), utc(end), utc(self.clock())
        width = WIDTHS[tf]
        require(before < until <= utc(closed_cutoff(now.isoformat(), tf))
                and before.timestamp() % width == until.timestamp() % width == 0
                and (until - before).total_seconds() <= 300 * width, 'RESEARCH_QUESTION_WINDOW')
        require(operation in ('CLOSED_HISTORY', 'HISTORICAL_RANGE', 'METHODS', 'SPECIALIST_EVIDENCE'),
                'RESEARCH_OPERATION_UNAUTHORIZED')
        from .engine_capabilities import FAMILY_PATHS, METHOD_PATHS
        require(method is None and operation != 'SPECIALIST_EVIDENCE' or
                operation in ('METHODS', 'SPECIALIST_EVIDENCE') and isinstance(method, str)
                and method in {*METHOD_PATHS, *FAMILY_PATHS, 'M32', 'M33'}, 'RESEARCH_METHOD_UNSUPPORTED')
        start, end = before.isoformat(), until.isoformat()
        semantic = (n, tf, start, end, operation, method)
        answer = self.answers.get(semantic)
        if answer is None:
            try:
                ids = self._answer(n, tf, start, end, operation, method, remaining)
                answer = {'status': 'ANSWERED', 'evidence_ids': ids}
            except (ContractError, OSError, ValueError, TypeError, KeyError) as error:
                code = str(error) if type(error) is ContractError else safe_error(error)
                answer = {'status': 'UNANSWERED', 'reason': code, 'evidence_ids': []}
            # A resource deferral or failure is kept in the question ledger.
            # The broker's own attempted/cache state prevents unbounded retry.
            self.answers[semantic] = answer
        return {'question_id': raw['id'], 'question_sha256': fact_id(raw),
                'question': raw['question'], 'decision_effects': raw['changes'],
                'essential': raw.get('essential', True),
                'scope': {'symbol': n, 'timeframe': tf, 'start': start, 'end': end,
                          'operation': operation, 'method': method}, **answer}

    def _specialist(self, n, tf, start, end, method, remaining):
        matches = []
        for nomination in self.sources.nominations:
            envelope = nomination.get('envelope')
            if (envelope is None or envelope.native_symbol != n or nomination['timeframe'] != tf
                    or nomination['method_id'] != method or utc(envelope.start) != utc(start)
                    or utc(envelope.end) != utc(end)):
                continue
            fact = self.sources.method_observations.get((n, tf, method, nomination['family']))
            if fact and fact.usable(as_of=self.clock(), native_symbol=n, cutoff=end, qualified=True):
                matches.append(self._fact(fact))
        if matches:
            return list(dict.fromkeys(matches))
        # Reuse the existing operator's qualified closed executed-bin route.
        # Point derivatives and relationships cannot answer a historical window.
        from .specialists import ORDERFLOW_TIMEFRAMES
        require(method == 'M22' and 'orderflow_read' in self.live_scope
                and self.report['mode'] == 'LIVE' and tf in ORDERFLOW_TIMEFRAMES
                and (utc(end) - utc(start)).total_seconds() == ORDERFLOW_TIMEFRAMES[tf],
                'QUALIFIED_SPECIALIST_INPUT_UNAVAILABLE')
        require(remaining() > 0, 'RESEARCH_SOURCE_TIME_BUDGET')
        from .ai_core import live_specialist_observations
        facts, _, _, partials, receipts, faults = live_specialist_observations(
            [{'row_id': 'scope', 'method': method, 'family': 'F6',
              'objective': 'CHECK_EXECUTED_FLOW'}],
            {'scope': {'native_symbol': n, 'timeframe': tf, 'cutoff': end}},
            self.members, client=self.client, as_of=self.clock(), mode='LIVE')
        ids = [self._fact(f) for f in facts.values() if f.usable(
            as_of=self.clock(), native_symbol=n, qualified=True, cutoff=end)]
        self.report['specialist_observations'].extend(receipts)
        self.report['source_faults'].extend(faults)
        require(bool(ids), 'SPECIALIST_WINDOW_PARTIAL' if partials else 'QUALIFIED_SPECIALIST_INPUT_UNAVAILABLE')
        return ids

    def _answer(self, n, tf, start, end, operation, method, remaining):
        if operation == 'SPECIALIST_EVIDENCE':
            return self._specialist(n, tf, start, end, method, remaining)
        bars, source = self._load(n, tf, start, end, remaining)
        history = self._history(n, tf, bars, source)
        self.windows[n, tf, end] = len(bars)
        if operation == 'CLOSED_HISTORY':
            return [history]
        if operation == 'HISTORICAL_RANGE':
            value = max(b.high for b in bars) - min(b.low for b in bars)
            return [self.index.add('HISTORY_CALCULATION', n, tf, end,
                    {'calculation': 'MAX_HIGH_MINUS_MIN_LOW', 'start': start, 'end': end},
                    numbers={'range': _number(value, 'USDT_PER_BASE')}, dependencies=(history,))]
        analyzed = self._analyze(n, tf, end, bars, source)
        if method:
            analyzed = [i for i in analyzed if self.index.items[i]['kind'] == 'METHOD'
                        and self.index.items[i]['payload']['method'] == method]
            require(bool(analyzed), 'RESEARCH_METHOD_UNAVAILABLE')
        return [history, *analyzed]

    def _analyze(self, n, tf, cutoff, bars, source):
        from .admission_facts import attach
        from .candidate_review import boundary_card, formation_cards
        from .family_engine import VERSION
        from .structures import boundary_events, swing_references

        now = self.clock()
        member = self.members[n]
        refs = [r for r in self.references if r.native_symbol == n and r.timeframe == tf
                and utc(r.valid_until) >= utc(now) and utc(r.available_at) <= utc(now)]
        ref_by_id = {r.id: r for r in refs}
        for ref in swing_references(bars, member.tick_size, as_of=now):
            ref_by_id.setdefault(ref.id, ref)
        refs = list(ref_by_id.values())
        for ref in refs:
            self._reference(ref)
        bench = self.histories.get(('ETHUSDT' if n == 'BTCUSDT' else 'BTCUSDT', tf))
        benchmark = bench[0] if bench and len(bench[0]) == len(bars) and utc(bench[0][-1].end) == utc(cutoff) else None
        inputs = self.sources.inputs_for(n, tf, cutoff, now)
        bundle = analyze_selected(bars, member.tick_size, cutoff=cutoff, as_of=now, benchmark=benchmark,
                                  references=refs, inputs=inputs,
                                  current_episodes=self.report['mode'] == 'LIVE')
        ids = self._methods(n, tf, cutoff, bundle, source, self.histories if benchmark else {})
        for b in bars:
            self.facts.setdefault(b.id, Fact(b.id, member, 'SELECTED_CLOSED_BAR', {'close': b.close},
                'USDT_PER_BASE', tf, b.end, b.end, b.available_at or b.received_at, b.received_at,
                'OFFICIAL_BINANCE_SELECTED', b.source_hash, 'EXACT_REPORTED', True, 'QUALIFIED',
                self.report['mode'], 300 * WIDTHS[tf]))
        new_cards, new_refs, _ = formation_cards(bundle, member, self.facts, cutoff=cutoff,
            as_of=now, mode=self.report['mode'],
            qualified_families=self.sources.qualified(n, tf, cutoff, as_of=now, formula_version=VERSION),
            origins=('AI_RESEARCH_INQUIRY',), freeze=lambda r: ref_by_id.get(r.id, r))
        self.references = list({r.id: r for r in [*refs, *new_refs, *self.references]}.values())
        # Only a legacy boundary card uses the legacy boundary reducer. Formal
        # cards are regenerated by their own selected family/method engine.
        for old in self.cards:
            if (old.native_symbol, old.timeframe) != (n, tf) or old.formation is not None \
                    or old.reference.id not in ref_by_id or utc(old.cutoff) == utc(cutoff):
                continue
            result = boundary_events(old.reference, bars, as_of=now)
            if not result['events']:
                continue
            provenance = fact_id(old.reference.id, cutoff, source['source_response_sha256'])
            got = source['receipt']['received_at_utc']
            self.facts[provenance] = Fact(provenance, member, 'CAUSAL_SEQUENCE', True, 'BOOLEAN',
                tf, cutoff, got, got, got, 'OFFICIAL_CLOSED_HISTORY', source['source_response_sha256'],
                'SYNCHRONIZED_REMOTE_RECONSTRUCTION', True, 'TRIAL', self.report['mode'], 2 * WIDTHS[tf])
            new_cards.append(boundary_card(old.reference, result, cutoff=cutoff, evidence_ids=(provenance,),
                primary_family=old.primary_family, origins=old.origins, qualification='TRIAL',
                mode=self.report['mode']))
        known = {c.id for c in self.cards}
        for card in new_cards:
            if card.id in known:
                ids.append(card.id)
                continue
            attached, _ = attach(card, self.facts, self.references, bars, member, source, None,
                                 self.config['session55']['economics'], as_of=now)
            from .contracts import Instrument
            carried = []
            for witness in self.report['consumed_obstacles']:
                if (witness['candidate_reference_id'] != card.reference.id
                        or witness['event_window_start'] != card.window_start
                        or witness['identity_hash'] !=
                        self.report['inventory']['identity_hashes'].get(n)):
                    continue
                raw = witness['fact']
                self.facts[raw['id']] = Fact(**{**raw, 'instrument': Instrument(**raw['instrument'])})
                carried.append(raw['id'])
            card = replace(card, evidence_ids=tuple(dict.fromkeys((*attached, *carried))))
            ids.extend(self._card(card, now))
        return ids

    def refresh(self, scope, index, *, remaining):
        n, tf, cutoff = scope
        if tf not in WIDTHS or n not in self.members or n in self.quarantined:
            return {'status': 'UNANSWERED', 'reason': 'CURRENT_SOURCE_NOT_AVAILABLE'}
        now = self.clock()
        prior = self.histories.get((n, tf))
        prior_windows = [size for (symbol, timeframe, _), size in self.windows.items()
                         if (symbol, timeframe) == (n, tf)]
        count = max([len(prior[0]) if prior else 0, *prior_windows]) or 300
        end = closed_cutoff(now, tf)
        start = (utc(end) - timedelta(seconds=count * WIDTHS[tf])).isoformat()
        return self.investigate({'id': fact_id('refresh', scope), 'operation': 'METHODS',
            'symbol': n, 'timeframe': tf, 'start': start, 'end': end,
            'question': 'Check current dependencies using the original methodology',
            'changes': ['Retain current interpretation', 'Revise or invalidate']},
            index, remaining=remaining)

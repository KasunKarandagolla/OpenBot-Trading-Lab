"""Offline corrective controls through the evidence broker and finding binder."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
import unittest

from researcher.contracts import ContractError, digest, utc
from researcher.family_engine import COMPRESSION_VERSION, VERSION, hypothesis, qualified_families
from researcher.method_engine import result
from researcher.observations import WIDTHS, iso_seconds
from researcher.query_planner import ResearchSources
from researcher.research import Fact
from researcher.research_loop import bind_room
from researcher.screening import closed_cutoff
import test_d82_session02a as prior
from test_session6a import bars, mirror, ref


class RoomEvidence(unittest.TestCase):
    def make_case(self, side=1, kind='SUPPLY_DEMAND_CANDIDATE', final=100, later=(), expires=False):
        _, _, members, histories, broker = prior.BroadIntegration().setup_evidence()
        name, tf = 'AAAUSDT', '1h'
        at = broker.clock()
        now = [at]
        broker.clock = lambda: now[0]
        cutoff = closed_cutoff(at, tf)
        windows = {}
        for lane, high in ((tf, 110), ('4h', 104)):
            end = closed_cutoff(at, lane)
            values = [(100, 101, 99, 100)] * 40
            if lane == tf:
                values[26] = (100, high, 99, 100)
                values[-1] = (final, final+1, final-1, final)
            else:
                values[26] = (100, 101, 99, 100)
                for i, value in enumerate(later, start=33):
                    values[i] = value
            start = int(utc(end).timestamp()) - len(values) * WIDTHS[lane]
            points = bars(values, name=name, tf=lane, start=start)
            if side == -1:
                points = mirror(points)
            sha = digest(f'{lane}-{side}-{kind}-{final}-{tuple(later)}'.encode())
            source = {**histories[name, lane][1], 'cutoff': end,
                      'source_response_sha256':sha, 'receipt': {
                          'response_sha256':sha, 'received_at_utc':at}}
            windows[name, lane] = (points, source)

        own = windows[name, tf][0]
        root = ref(own, lo=98 if side == 1 else 102, hi=98 if side == 1 else 102,
                   known=18, side=-side, kind='SWING_LOW' if side == 1 else 'SWING_HIGH')
        higher_bars = windows[name, '4h'][0]
        point = kind in ('SWING_HIGH', 'SWING_LOW', 'RANGE_TOP', 'RANGE_BOTTOM')
        lo, hi = (104, 104 if point else 106) if side == 1 else (96 if point else 94, 96)
        obstacle = ref(higher_bars, lo=lo, hi=hi, side=side if point else -side, kind=kind, known=26)
        obstacle = replace(obstacle, dependency_ids=(higher_bars[26].id,),
                           valid_until=higher_bars[30].end if expires else obstacle.valid_until)
        broker.acquired_histories = windows
        broker.histories = {}
        broker.references = (root, obstacle)
        price = Fact('fixture-close', members[name], 'STRUCTURAL_CUTOFF_PRICE', own[-1].close,
                     'USDT_PER_BASE', tf, cutoff, cutoff, cutoff, cutoff,
                     'OFFICIAL_CLOSED_HISTORY','a'*64,'EXACT_REPORTED', True, 'QUALIFIED',
                     'SYNTHETIC', 24*3600)
        broker.facts[price.id] = price
        card = SimpleNamespace(native_symbol=name, timeframe=tf, reference=root, cutoff=cutoff,
                               evidence_ids=(price.id,), primary_family='F2', method_ids=('M02',))
        local_ref = broker._reference(root)
        local_history = broker._history(name, tf, *windows[name,tf])
        candidate = broker.index.add('CANDIDATE', name, tf, cutoff,
            {'reference_id':local_ref, 'primary_family':'F2', 'method_ids':['M02']},
            dependencies=(local_ref, local_history), qualification='TRIAL')
        return broker, card, candidate, obstacle, now

    def test_mirrored_zones_and_pivots_bind_real_distance(self):
        for side, point_kinds in ((1, ('SWING_HIGH', 'RANGE_TOP')), (-1, ('SWING_LOW', 'RANGE_BOTTOM'))):
            for kind in (*point_kinds, 'FVG_CANDIDATE', 'IFVG_CANDIDATE',
                         'ORDER_BLOCK_CANDIDATE', 'SUPPLY_DEMAND_CANDIDATE'):
                with self.subTest(side=side, kind=kind):
                    broker, card, candidate, obstacle, now = self.make_case(side, kind)
                    direction = 'BULLISH' if side == 1 else 'BEARISH'
                    room = broker._higher_structural_room(card, candidate, direction, now[0])
                    items = broker.index.items
                    _, payload = bind_room(room, candidate, direction, 'M02',
                                           ('AAAUSDT','1h'), now[0], items, items)
                    self.assertEqual(payload['first_obstacle_id'], obstacle.id)
                    self.assertEqual(payload['gross_room'], D(4))
                    self.assertNotEqual(card.reference.id, obstacle.id)
                    with self.assertRaisesRegex(ContractError, 'RESEARCH_ROOM_BINDING'):
                        bind_room(room, candidate, 'BEARISH' if side == 1 else 'BULLISH', 'M02',
                                  ('AAAUSDT','1h'), now[0], items, items)

    def test_untouched_entered_crossed_consumed_invalidated_and_expired(self):
        cases = [
            (100, (), False, 'ROOM_OBSERVED'),
            (105, ((103, 105, 102, 105),), False, 'ROOM_AT_OBSTACLE'),
            (107, ((107, 108, 107, 107),), False, None),
            (100, ((103, 106, 103, 105),), False, None),
            (100, ((107, 108, 107, 107), (108, 109, 107, 108)), False, None),
            (100, (), True, None),
        ]
        for final, path, expired, expected in cases:
            with self.subTest(final=final, path=path, expired=expired):
                broker, card, candidate, obstacle, now = self.make_case(final=final, later=path, expires=expired)
                room = broker._higher_structural_room(card, candidate, 'BULLISH', now[0])
                payload = broker.index.items[room]['payload'] if room else {}
                if expected:
                    self.assertEqual((payload['first_obstacle_id'], payload['status']), (obstacle.id, expected))
                else:
                    self.assertNotEqual(payload.get('first_obstacle_id'), obstacle.id)

    def test_derived_room_uses_actual_qualified_windows_and_freezes_reference(self):
        broker, card, candidate, obstacle, now = self.make_case()
        own, _ = broker.acquired_histories['AAAUSDT', '1h']
        benchmark, source = broker.acquired_histories['AAAUSDT', '4h']
        shaped = [(b.open, 104 if i == 26 else b.high, b.low, b.close) for i, b in enumerate(benchmark)]
        broker.acquired_histories['AAAUSDT', '4h'] = (
            bars(shaped, name='AAAUSDT', tf='4h', start=benchmark[0].open_ms//1000), source)
        broker.references = (card.reference,)
        price = broker._room_price(card, now[0])
        local = broker._structural_room(card, candidate, 'BULLISH', now[0], price, scope='LOCAL')
        higher = broker._higher_structural_room(card, candidate, 'BULLISH', now[0])
        items = broker.index.items
        for identifier, expected in ((local, 10), (higher, 4)):
            _, payload = bind_room(identifier, candidate, 'BULLISH', 'M02',
                                   ('AAAUSDT','1h'), now[0],items,items)
            self.assertEqual(payload['gross_room'], D(expected))
            self.assertEqual(items[payload['first_obstacle_id']]['payload']['kind'], 'SWING_HIGH')
        broker.acquired_histories.pop(('AAAUSDT', '4h'))
        self.assertIsNone(broker._higher_structural_room(card, candidate, 'BULLISH', now[0]))

    def test_refresh_preserves_old_dual_scope_and_consumed_parent(self):
        from researcher.revalidation import changed_research_dependencies
        broker, card, candidate, obstacle, now = self.make_case()
        index = broker.index
        before = now[0]
        price = broker._room_price(card, before)
        rooms = [broker._structural_room(card, candidate, 'BULLISH', before, price, scope=scope)
                 for scope in ('LOCAL', 'HIGHER_TIMEFRAME')]
        old = {i: index.items[i].copy() for i in rooms}
        now[0] = (utc(closed_cutoff(before, '4h')) + timedelta(hours=4, minutes=1)).isoformat()
        for lane, close in (('1h', 102), ('4h', 107)):
            points, source = broker.acquired_histories['AAAUSDT',lane]
            end = closed_cutoff(now[0],lane)
            extra = int((utc(end)-utc(points[-1].end)).total_seconds()) // WIDTHS[lane]
            seq = bars([(close, close+1, 104 if lane=='4h' else close-1, close)]*extra,
                       name='AAAUSDT',tf=lane,start=points[-1].end_ms//1000)
            sha = digest(f'{lane}-rolled'.encode())
            broker.acquired_histories['AAAUSDT',lane] = ([*points,*seq],
                {**source,'cutoff':end,'source_response_sha256':sha,
                 'receipt':{'received_at_utc':now[0],'response_sha256':sha}})

        scope = ('AAAUSDT','1h',closed_cutoff(now[0],'1h'))
        deps = changed_research_dependencies({'evidence_ids':rooms},index.items,now[0])[scope]['dependencies']
        update = broker.refresh(scope,index,dependencies=deps,remaining=lambda:500)
        summary = index.items[update['evidence_ids'][0]]['payload']
        rechecks = {check['prior_room_id']:check for check in summary['room_rechecks']}
        old_local, old_higher = rooms
        self.assertEqual(rechecks[old_higher]['status'],'CONSUMED')
        self.assertEqual(rechecks[old_higher]['prior_obstacle_cutoff'],old[old_higher]['payload']['obstacle_cutoff'])
        self.assertEqual(rechecks[old_higher]['obstacle_id'],obstacle.id)
        self.assertEqual(rechecks[old_local]['status'],'ACTIVE')
        refreshed = rechecks[old_local]['current_room_id']
        paired, measured = bind_room(refreshed,None,'BULLISH','M02',scope[:2],now[0],index.items,index.items)
        self.assertEqual(measured['gross_room'],D(8))
        self.assertEqual(index.items[paired]['payload']['prior_candidate_id'],candidate)
        self.assertEqual(index.items[paired]['payload']['reference_id'],card.reference.id)
        self.assertEqual({i:index.items[i] for i in rooms},old)

    def test_material_expired_book_rechecks_room_at_same_closed_cutoff(self):
        from unittest.mock import Mock
        from researcher.revalidation import changed_research_dependencies
        broker, card, candidate, _, now = self.make_case()
        price = [D(100)]
        def pulse(*args, **kwargs):
            value = price[0]
            return [{'kind':'book', 'observations':[{'native_symbol':'AAAUSDT',
                'values':{'bid':value-D('.01'), 'ask':value+D('.01'), 'spread_bps':D(2)},
                'source_response_sha256':digest(str(value).encode()),
                'source_time_utc':now[0], 'received_at_utc':now[0]}]}]
        broker.api.pulse = Mock(side_effect=pulse)
        quote, *_ = broker._point('AAAUSDT','1h','BOOK',lambda:500)
        closed_price = broker._room_price(card, now[0])
        room = broker._structural_room(card, candidate, 'BULLISH', now[0], closed_price,
                                       scope='HIGHER_TIMEFRAME')
        price[0] = D(103)
        now[0] = (utc(now[0])+timedelta(seconds=45)).isoformat()
        scope = ('AAAUSDT','1h',card.cutoff)
        changes = changed_research_dependencies({'evidence_ids':[room,quote]},broker.index.items,now[0])
        self.assertEqual(changes[scope]['dependencies'][0]['reason'],'ROOM_POINT_EXPIRED')
        update = broker.refresh(scope,broker.index,remaining=lambda:500,dependencies=changes[scope]['dependencies'])
        items = broker.index.items
        current = next(i for i in update['evidence_ids'] if items[i]['kind']=='STRUCTURAL_ROOM')
        _, bound = bind_room(current,None,'BULLISH','M02',scope[:2],now[0],items,items)
        self.assertEqual(bound['price_scope'],'CURRENT_POINT')
        self.assertEqual(bound['gross_room'],D(1))
        points = ('AAAUSDT','CURRENT','BOOK')
        broker.refresh(points,broker.index,remaining=lambda:500,dependencies=changes[points]['dependencies'])
        self.assertEqual(broker.api.pulse.call_count,2)


class FormulaVersions(unittest.TestCase):
    def test_compression_version_never_inherits_legacy_scope(self):
        scope = {'exact_contracts':['AAAUSDT'], 'timeframes':['1h'],
                 'mode':'SYNTHETIC', 'venue':'BINANCE_USDM', 'authorized_read_only':True,
                 'rights_verified':True, 'oracle_receipt_hash':'fixture', 'source_id':'fixture',
                 'formation_causality_verified':True,
                 'valid_from':'2026-10-01T00:00:00Z', 'valid_until':'2026-11-01T00:00:00Z'}
        at = '2026-10-02T00:00:00Z'
        old = {**scope, 'formula_version':VERSION, 'families':['F1','F3']}
        new = {**scope, 'formula_version':COMPRESSION_VERSION, 'families':['F1','F3']}
        sources = ResearchSources(mode='SYNTHETIC', certificates=[old])
        self.assertEqual(qualified_families(sources, 'AAAUSDT', '1h', at, as_of=at), {'F1'})
        sources = ResearchSources(mode='SYNTHETIC', certificates=[new])
        self.assertEqual(qualified_families(sources, 'AAAUSDT', '1h', at, as_of=at), {'F3'})
        self.assertEqual(hypothesis('F3')['formula_version'], COMPRESSION_VERSION)
        self.assertEqual(hypothesis('F1')['formula_version'], VERSION)
        self.assertEqual(result('M30')['version'], 'method-engine-d82.3')
        self.assertEqual(result('M29')['version'], 'method-engine-d82.2')

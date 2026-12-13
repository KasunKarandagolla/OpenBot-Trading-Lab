"""Network-free controls for Session 02A. Prices and receipts are fixtures."""
import csv
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from researcher.candidate_review import _sequence
from researcher.contracts import ContractError, digest, encode, utc
from researcher.family_engine import (boundary_family, compression_family, discovery_transitions,
                                      evaluate_families, shock_family)
from researcher.measurements import chronological_measurements, residual_persistence
from researcher.observations import WIDTHS, iso_seconds
from researcher.query_planner import ResearchSources
from researcher.research_evidence import ResearchEvidence, research_overview
from researcher.screening import closed_cutoff
from test_session5 import FakeAPI
from test_session6a import START, TICK, bars, flat, mirror, ref


class StructuralTransitions(unittest.TestCase):
    def test_bar_identity_uses_the_original_canonical_bytes(self):
        b=replace(flat(1)[0],native_symbol='?USDT',buy_quote=D('12.3000'))
        original=[b.native_symbol,b.timeframe,b.open_ms,b.open,b.high,b.low,b.close,
                  b.base_volume,b.quote_volume,b.buy_base,b.buy_quote,b.trades]
        self.assertEqual(b.id,digest(encode(original).encode()))

    def test_direct_pressure_reclaim_rebreak_and_expiry_mirror(self):
        data = [(99,100,97,98),(98,99,97,98),(99,102,99,101),
                (100,103,100,102),(102,104,102,103),(103,103,98,99),
                (99,103,99,102),(102,103,101,102),(102,104,102,103)]
        for side,series in ((1,bars(data)),(-1,mirror(bars(data)))):
            with self.subTest(side=side):
                root=ref(series,side=side)
                def run(family, history=series, reference=root):
                    return boundary_family(family,reference,history,as_of=history[-1].end)
                full=run('F2')
                self.assertEqual(full['details']['break_types'],['DIRECT','DIRECT'])
                self.assertTrue(full['details']['acceptance_verified'])
                approved,ids=_sequence(SimpleNamespace(primary_family='F2',formation={'families':{'F2':full}}))
                self.assertTrue(approved)
                self.assertEqual(ids[0],[e['id'] for e in full['timeline'] if e['kind']=='BUFFERED_OUTSIDE_CLOSE'][-1])
                incomplete=run('F2',series[:-2])
                self.assertFalse(_sequence(SimpleNamespace(primary_family='F2',
                    formation={'families':{'F2':incomplete}}))[0])
                self.assertIn('ACCEPTANCE_FAILED',[e['kind'] for e in full['timeline']])
                self.assertIn('OUTSIDE_ADVANCEMENT',[e['kind'] for e in full['timeline']])
                self.assertTrue(all(e['reference_id']==root.id for e in full['timeline']))
                self.assertEqual(run('F2',series[:6])['timeline'],full['timeline'][:len(run('F2',series[:6])['timeline'])])
                self.assertNotIn('REVERSAL_FAILED_REBREAK_SAME_REFERENCE',[e['kind'] for e in run('F5')['timeline']])
                expiry=run('F2',reference=replace(root,valid_until=series[-2].end))
                self.assertEqual((expiry['status'],expiry['verdict']),('STALE','UNKNOWN'))
        pressured=bars([(99,100,97,99),(99,100,98,99),(98,98,97,97),
                        (99,100,98,99),(100,102,99,101)])
        self.assertEqual(boundary_family('F2',ref(pressured),pressured,as_of=pressured[-1].end)
                         ['details']['break_types'],['PRESSURED'])

    def test_expansion_retraces_then_advances_on_both_sides(self):
        old=[(100,105,95,100)]*159
        quiet=[(100,100.2,99.8,100)]*16
        response=[(100,110,100,110),(110,111,100,101),(101,113,101,112)]
        series=bars(old+quiet+response)
        for symbol_side,history in ((1,series),(-1,mirror(series))):
            root=ref(history,known=158,side=symbol_side)
            held=compression_family(history[:-1],TICK,(root,),latest=True)
            advanced=compression_family(history,TICK,(root,),latest=True)
            self.assertEqual(held['details']['expansion_retention_fraction'],D('.1'))
            self.assertLess(held['details']['expansion_follow_through_atr'],0)
            self.assertEqual(held['stage'],'DEVELOPING')
            self.assertEqual(advanced['timeline'][-1]['kind'],'DIRECTIONAL_ADVANCEMENT')
            self.assertEqual(advanced['direction'],symbol_side)
            self.assertGreater(advanced['details']['expansion_follow_through_atr'],0)
            for value,expected in ((held,False),(advanced,True)):
                card=SimpleNamespace(primary_family='F3',formation={'families':{'F3':value}})
                self.assertEqual(_sequence(card)[0],expected)
        wick_only=bars(old+quiet+[(100,122,99,102)])
        invalid=compression_family(wick_only,TICK,(ref(wick_only,known=158),),latest=True)
        self.assertEqual(invalid['stage'],'EARLY')
        self.assertNotIn('FIRST_DISPLACEMENT',[e['kind'] for e in invalid['timeline']])

    def test_quiet_state_and_contraction_are_independent_of_pace(self):
        stable=flat(40,span=1)
        wide=flat(24,span=4)+flat(16,span=1,start=START+24*3600)
        quiet=chronological_measurements(stable,TICK)
        contraction=chronological_measurements(wide,TICK)
        self.assertEqual(quiet['range_width_fraction'],contraction['range_width_fraction'])
        self.assertEqual(quiet['width_log_change'],0)
        self.assertLess(contraction['width_log_change'],0)
        self.assertIsNone(quiet['signed_efficiency'])
        for prices,sign in ((list(range(80,97))+[96]*16,-1),([96]*17+list(range(97,113)),1)):
            sample=bars([(p,p+1,p-1,p) for p in prices])
            self.assertEqual(chronological_measurements(sample,TICK)['log_pace_change_per_bar'].compare(0),sign)

    def test_4h_event_anchor_preserves_scope_and_requires_complete_history(self):
        prices=[100]*20+[116,114,108,104,102]
        sample=bars([(p,p+1,p-1,p) for p in prices],tf='4h')
        root=ref(sample,known=3,kind='SWING_HIGH')
        def evaluate(data, anchor=root):
            return evaluate_families(data,TICK,cutoff=data[-1].end,as_of=data[-1].end,
                references=(anchor,),selection='F7',current_episodes=True)[0]
        result=evaluate(sample)
        self.assertEqual(result['details']['anchor_reference_id'],root.id)
        self.assertEqual(result['details']['anchor_ms'],sample[4].open_ms)
        self.assertIn('FAILED_FURTHER_PROGRESS_RETURN',[e['kind'] for e in result['timeline']])
        self.assertNotEqual(result['stage'],'CONFIRMED')
        card=SimpleNamespace(primary_family='F7',formation={'families':{'F7':result}})
        self.assertFalse(_sequence(card)[0])
        self.assertEqual(evaluate(sample[:12])['status'],'INSUFFICIENT_HISTORY')
        with self.assertRaisesRegex(ContractError,'MISSING_OR_MISALIGNED_BARS'):
            evaluate(sample[:9]+sample[10:])
        options={'cutoff':sample[-1].end,'as_of':sample[-1].end}
        future=bars([(110,122,99,112)],tf='4h',start=sample[-1].end_ms//1000)
        self.assertEqual(discovery_transitions(sample,TICK,**options),
                         discovery_transitions([*sample,*future],TICK,**options))
        late=replace(sample[-1],available_at=None,received_at=future[-1].end)
        with self.assertRaisesRegex(ContractError,'SOURCE_NOT_AVAILABLE'):
            discovery_transitions([*sample[:-1],late],TICK,**options)

    def test_relative_sign_vs_magnitude_and_aligned_shock(self):
        tiny=[{'residual':D('0.00001'),'raw_relative_log_return':D('.01'),
               'asset_log_return':D('.01'),'training_residuals':[D('.002')]*32}]*3
        rel=residual_persistence(tiny)
        self.assertEqual(rel['direction'],1)
        self.assertFalse(rel['above_typical_prior_block'])
        self.assertEqual(rel['residual_sum_log'],D('.00003'))
        asset=flat(40)+bars([(100,114,99,113)],start=START+40*3600)
        local=flat(41,name='BTCUSDT')
        common=local[:-1]+bars([(100,114,99,113)],name='BTCUSDT',start=START+40*3600)
        a=shock_family(asset,TICK,benchmark=local)['details']['aligned_benchmark_response']
        b=shock_family(asset,TICK,benchmark=common)['details']['aligned_benchmark_response']
        self.assertGreater(b['same_bar_tr_atr_previous'],a['same_bar_tr_atr_previous'])
        self.assertEqual(b['same_bar_body_direction'],1)


class BroadIntegration(unittest.TestCase):
    def setup_evidence(self, coverage_time=lambda:900, names=('AAAUSDT','BTCUSDT')):
        at='2026-10-27T14:05:00+00:00'
        api=FakeAPI(at,names=names)
        inv=api.inventory()
        members={member.native_symbol:member for member in inv.instruments}
        cutoffs={tf:closed_cutoff(at,tf) for tf in WIDTHS}
        windows={}
        for tf in WIDTHS:
            window,source=api.klines(members['AAAUSDT'],timeframe=tf,cutoff=cutoffs[tf],bars=159)
            windows['AAAUSDT',tf]=(window,source)
        report={'mode':'SYNTHETIC','frozen_cutoffs':cutoffs,'nominations':[],'packs':[],'causal_packs':[],
                'selected_research':[],'source_faults':[],'specialist_observations':[]}
        broker=ResearchEvidence(report,members=members,facts={},cards=(),references=(),histories={},
            acquired_histories=windows,structural_time=coverage_time,
            api=api,client=None,sources=ResearchSources(mode='SYNTHETIC'),live_scope=(),
            clock=lambda:at,config={},quarantined=set(),inventory=inv)
        return api,inv,members,windows,broker

    def test_all_lanes_use_native_history_without_selecting_or_reacquiring(self):
        api,inv,members,windows,broker=self.setup_evidence()
        report=broker.coverage(inv)
        self.assertFalse(report['structure_complete'])
        self.assertEqual(report['selected_symbol_timeframes'],0)
        self.assertTrue(all(lane['chronology_evaluated_count']==1 for lane in report['price_coverage'].values()))
        self.assertEqual(len(broker.broad_discovery),3)
        self.assertFalse(any(r['kind']=='HISTORICAL_BAR' for r in broker.index.items.values()))
        overview,table,_=research_overview('fixture',broker.index,members,report,(),
            {'items':[]},broker.clock())
        for row in csv.DictReader(StringIO(table)):
            if row['symbol']=='AAAUSDT':
                self.assertIn('outside_legacy_nominations',row['discovery_channels'])
                record=broker.index.items[row['structure_evidence_id']]
                self.assertEqual(record['qualification'],'TRIAL')
                self.assertEqual(len(record['payload']['families']),9)
            else:
                self.assertEqual(row['structural_status'],'UNAVAILABLE')
        for tf in WIDTHS:
            history,source=windows['AAAUSDT',tf]
            start=iso_seconds(history[-16].open_ms//1000)
            end=history[-1].end
            got,origin=broker._load('AAAUSDT',tf,start,end,lambda:900)
            self.assertEqual(got,history[-16:])
            self.assertIs(origin,source)
        self.assertEqual(broker.history_reuse,3)
        self.assertEqual(api.sample_calls,3)

    def test_structural_deferral_remains_separate_from_unavailable(self):
        _,inv,_,_,broker=self.setup_evidence(coverage_time=lambda:0)
        for lane in broker.coverage(inv)['price_coverage'].values():
            self.assertEqual(lane['structural_status_counts'],{'DEFERRED':1,'UNAVAILABLE':1})
            self.assertEqual(lane['chronology_evaluated_count'],0)

    def test_stale_mixed_and_no_event_keep_separate_current_counts(self):
        for family_states, expected, evaluated in (
                (['STALE']*9,'HISTORICAL_STALE',0),
                (['STALE']*8+['NO_EVENT_IN_COMPLETE_WINDOW'],'MIXED_STALE_AND_NO_EVENT',1),
                (['NO_EVENT_IN_COMPLETE_WINDOW']*9,'OBSERVED_NO_EVENT',9),
                (['INSUFFICIENT_HISTORY']*9,'INSUFFICIENT_HISTORY',0)):
            with self.subTest(expected=expected):
                _,inv,_,_,broker=self.setup_evidence()
                for record in broker.broad_discovery.values():
                    families=broker.index.items[record]['payload']['families']
                    for family,state in zip(families.values(),family_states,strict=True):
                        family.update(status=state,stage='UNKNOWN')
                scope=broker.coverage(inv)
                lane=scope['price_coverage']['1h']
                self.assertEqual(lane['structural_status_counts'][expected],1)
                self.assertEqual(lane['all_families_evaluated_count'],int(evaluated==9))
                self.assertEqual(lane['historical_chronology_evaluated_count'],int(expected!='INSUFFICIENT_HISTORY'))

    def test_exact_warmup_cannot_claim_no_expansion(self):
        source=bars([(100,105,95,100)]*143+[(100,100.2,99.8,100)]*16)
        early=compression_family(source,TICK,())
        self.assertEqual(early['status'],'INSUFFICIENT_HISTORY')
        self.assertEqual(early['details']['reason'],'NO_POST_QUIET_OBSERVATION_WINDOW')
        self.assertIsNotNone(early['details']['past_only_quiet_percentile'])
        self.assertEqual(compression_family(source[-33:],TICK,())['details']['reason'],'QUIET_BASELINE_INCOMPLETE')

    def test_external_anchor_binds_source_receipt_and_exact_reducer_inputs(self):
        _,_,_,windows,broker=self.setup_evidence()
        history,source=windows['AAAUSDT','4h']
        cutoff=history[-1].end
        start=history[-20].open_ms
        receipt={**source['receipt'],'response_sha256':'a'*64}
        supplied={'native_symbol':'AAAUSDT','timeframe':'4h','anchor_ms':start,
                  'anchor_known_at':iso_seconds(start//1000),'anchor_reference_id':'fixture-event',
                  'selection_scope':{'kind':'PREDECLARED_EVENT'},'source_id':'FIXTURE_M19',
                  'source_response_sha256':receipt['response_sha256'],
                  'receipt':receipt,'available_at':receipt['received_at_utc']}
        broker.sources.inputs_for=lambda n,tf,*_: {'event_anchor':supplied} if tf=='4h' else {}
        broker._catalogue_transitions(lambda:900)
        result=broker.index.items[broker.broad_discovery['AAAUSDT','4h']]
        scope=broker.index.items[result['depends_on'][0]]
        anchor=broker.index.items[scope['payload']['external_anchor_id']]
        self.assertEqual(scope['depends_on'],[anchor['id']])
        self.assertEqual(anchor['payload']['receipt'],receipt)
        self.assertEqual(anchor['payload']['anchor_reference_id'],'fixture-event')
        self.assertEqual(scope['payload']['seed_start_ms'],history[0].open_ms)
        self.assertEqual(scope['cutoff'],cutoff)
        self.assertEqual(result['qualification'],'TRIAL')
        broker.sources.inputs_for=lambda *_: {'event_anchor':{**supplied,'available_at':'2027-01-01T00:00:00Z'}}
        broker._catalogue_transitions(lambda:900)
        result=broker.index.items[broker.broad_discovery['AAAUSDT','4h']]
        self.assertIn('EXTERNAL_ANCHOR_PROVENANCE',result['payload']['external_anchor_status'])

    def test_closed_predicate_requires_ordered_same_reference_with_bound_history(self):
        from researcher.engine_capabilities import analyze_selected
        _,_,_,windows,broker=self.setup_evidence()
        origin,source=windows['AAAUSDT','1h']
        history=bars([(98,99,97,98)]*16+[(99,102,99,101),(101,103,100,102),(102,104,101,103)],
                     name='AAAUSDT',start=origin[-19].open_ms//1000)
        cutoff=history[-1].end
        root=ref(history,known=15)
        broker._reference(root)
        history_id=broker._history('AAAUSDT','1h',history,source)
        bundle=analyze_selected(history,TICK,cutoff=cutoff,as_of=broker.clock(),
                                references=(root,),selection='F2',current_episodes=True)
        results=broker._methods('AAAUSDT','1h',cutoff,bundle,source,{('AAAUSDT','1h'):(history,source)},history=history_id)
        accepted=broker.index.items[results[0]]
        self.assertEqual(accepted['payload']['qualification'],'QUALIFIED_CLOSED_STRUCTURAL_PREDICATE')
        self.assertEqual(accepted['payload']['qualified_reference_id'],root.id)
        self.assertEqual(len(accepted['payload']['qualified_event_ids']),2)
        entry=bundle['families'][0]
        incomplete=set(broker.index.items[history_id]['depends_on'])-{history[-1].id}
        self.assertIsNone(broker._positive_predicate('F2',entry,incomplete,cutoff,broker.clock()))

    def test_higher_lane_room_binds_same_candidate_and_closes(self):
        from researcher.research import Fact
        from researcher.research_loop import bind_room
        _,_,members,windows,broker=self.setup_evidence()
        native, source=windows['AAAUSDT','4h']
        high=bars([(100,101,99,100)]*6+[(100,104,99,100)]+[(100,101,99,100)]*8,
                  name='AAAUSDT',tf='4h',start=native[-15].open_ms//1000)
        scope=('AAAUSDT','1h')
        broker.acquired_histories['AAAUSDT','4h']=(high,source)
        cutoff=windows[scope][0][-1].end
        local=ref(windows[scope][0],lo=98,hi=98,known=150)
        higher=replace(ref(high,lo=104,hi=104,known=6,kind='SWING_HIGH'),dependency_ids=(high[6].id,))
        broker.references=(local,higher)
        local_id=broker._reference(local)
        candidate_id=broker.index.add('CANDIDATE',*scope,cutoff,
            {'reference_id':local_id,'primary_family':'F2'},dependencies=(local_id,),qualification='TRIAL')
        # Bind the defining local candle, just as the ordinary card writer does.
        broker._history(*scope,*windows[scope])
        price=Fact('local-fixture-close',members['AAAUSDT'],'STRUCTURAL_CUTOFF_PRICE',D(100),'USDT_PER_BASE',
                   '1h',cutoff,cutoff,cutoff,cutoff,'OFFICIAL_CLOSED_HISTORY','a'*64,'EXACT_REPORTED',
                   True,'QUALIFIED','SYNTHETIC',3600)
        broker.facts[price.id]=price
        card=SimpleNamespace(native_symbol='AAAUSDT',timeframe='1h',reference=local,cutoff=cutoff,
                             evidence_ids=(price.id,),primary_family='F2',method_ids=('M02',))
        room_id=broker._higher_structural_room(card,candidate_id,'BULLISH',broker.clock())
        bound,room=bind_room(room_id,candidate_id,'BULLISH','F2',scope,broker.clock(),broker.index.items,broker.index.items)
        self.assertEqual(bound,candidate_id)
        self.assertEqual(room['obstacle_timeframe'],'4h')
        self.assertEqual(room['gross_room'],D(4))
        self.assertEqual(room['room_bps'],D(400))
        broker.invalidated_references.add(higher.id)
        self.assertIsNone(broker._higher_structural_room(card,candidate_id,'BULLISH',broker.clock()))

    def test_oi_native_change_is_existing_history_with_quantity_and_value(self):
        api,_,_,_,broker=self.setup_evidence()
        end_ms=int(utc(broker.clock()).timestamp()*1000)
        sample=[{'timestamp':end_ms-(11-i)*300000,'symbol':'AAAUSDT',
                 'sumOpenInterest':str(100+i),'sumOpenInterestValue':str(500+2*i)} for i in range(12)]
        api.http.request=Mock(return_value=SimpleNamespace(body=encode(sample).encode(),
            receipt={'received_at_utc':broker.clock(),'response_sha256':'SYNTHETIC'}))
        ids=broker._point('AAAUSDT','1h','M26',lambda:900)
        self.assertEqual(len(ids),3)
        record=broker.index.items[ids[-1]]
        self.assertEqual(record['numbers']['native_quantity_change_fraction']['value'],D('.11'))
        self.assertEqual(record['numbers']['notional_value_change_fraction']['value'],D('.044'))
        self.assertEqual(utc(record['payload']['window_end'])-utc(record['payload']['window_start']),timedelta(minutes=55))
        self.assertEqual(broker._point('AAAUSDT','1h','M26',lambda:900),ids)
        api.http.request.assert_called_once_with('binance_oi_history',
            query={'symbol':'AAAUSDT','period':'5m','limit':12})

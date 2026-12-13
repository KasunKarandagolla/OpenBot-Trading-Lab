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

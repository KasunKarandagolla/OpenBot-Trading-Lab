from dataclasses import replace
from decimal import Decimal as D
import json
import unittest

from researcher.candidate_review import (active_coin_watches, boundary_card,
    conditional_research, formation_cards, review_card)
from researcher.contracts import encode, utc
from researcher.family_engine import compression_family, shock_family, value_reversion
from researcher.handoff import decode_export, make_export
from researcher.method_engine import crt, ote, select_crt_parent
from researcher.observations import WIDTHS, iso_seconds
from researcher.research import Fact
from researcher.specialists import first_profile_revisit, true_profile
from researcher.structures import ResearchLedger, boundary_events, gap_lifecycle, zone_lifecycle
from test_session5 import instrument
from test_session6a import START, TICK, bars, flat, ref, tape
from test_live_specialists import derivatives, members, RECEIVED
from researcher.specialists import derivatives_observation


class SharedMethodIntelligence(unittest.TestCase):
    def test_archived_reference_keeps_its_scale_without_unrelated_dependency_proof(self):
        history=flat()
        archived=ref(history,known=15)
        rebuilt=replace(archived,atr=archived.atr*2,dependency_ids=(history[0].id,),
                        availability_basis='ACTUAL',available_at=history[18].end)
        ledger=ResearchLedger(':memory:')
        try:
            ledger.record(archived,(),cutoff=history[-1].end)
            chosen=ledger.freeze_reference(rebuilt)
            self.assertEqual((chosen.id,chosen.atr,chosen.dependency_ids),
                             (archived.id,archived.atr,()))
            self.assertEqual(chosen.availability_basis,'ARCHIVED_SCALE_UNVERIFIED')
        finally:
            ledger.close()

    def test_ote_rejects_incompatible_context_independently(self):
        history=flat()
        good=ref(history,lo=95,hi=97,known=15,kind='ORDER_BLOCK_CANDIDATE')
        scope={'native_symbol':good.native_symbol,'timeframe':good.timeframe}
        start={**scope,'kind':'SWING_LOW','index':3,'known_at':history[5].end,
            'available_at':history[5].end,'price':D(90),'id':'A','pivot_bar_id':'A_BAR'}
        end={**scope,'kind':'SWING_HIGH','index':10,'known_at':history[12].end,
            'available_at':history[12].end,'price':D(110),'id':'B','pivot_bar_id':'B_BAR'}
        cutoff=history[-2].end
        cases=(good,replace(good,native_symbol='ETHUSDT'),
            replace(good,timeframe='4h'),replace(good,direction=-1),
            replace(good,available_at=history[-1].end,origin='LATE'),
            replace(good,source_ids=('A_BAR',),origin='DEPENDENT'),
            replace(good,origin='INVALIDATED'))
        for index,zone in enumerate(cases):
            with self.subTest(index=index):
                outcome=ote(start=start,end=end,price=96,known_at=history[12].end,
                    at=cutoff,zones=(zone,),zone_states={zone.id:{'active':index!=6}})
                self.assertEqual(outcome['retracement'],D('.7'))
                self.assertEqual(outcome['contextual_candidate'],index==0)
                self.assertFalse(outcome['independent_confirmation'])

    def test_gap_and_zone_share_lifecycle_but_retain_distinct_interpretations(self):
        history=bars([(100,101,99,100),(102,104,101,103),(105,106,104,105),
            (104,105,103,104),(107,108,106,107),(103,105,100,104),
            (99,100,98,99),(99,100,98,99),(100,102,99,100),(106,107,105,106)])
        def gap(end):
            return gap_lifecycle(history[:end],TICK,as_of=history[end-1].end)[0]
        self.assertEqual(gap(3)['status'],'ACTIVE')
        self.assertEqual(gap(4)['status'],'ACTIVE')
        self.assertIn('LATER_ZONE_RESPONSE',[e['kind'] for e in gap(5)['events']])
        self.assertEqual(gap(6)['status'],'CONSUMED')
        self.assertEqual(gap(8)['status'],'INVALIDATED')
        self.assertEqual(gap(9)['status'],'IFVG_CANDIDATE')
        self.assertEqual(gap(10)['status'],'IFVG_INVALIDATED')
        self.assertFalse(gap(10)['role_flip_active'])
        state=zone_lifecycle(gap(10)['reference'],history,as_of=history[-1].end)
        self.assertEqual(state['status'],gap(10)['status'])

    def test_gap_consumption_uses_union_of_overlaps_without_executed_fill_claim(self):
        history=bars([(100,101,99,100),(102,104,101,103),(105,106,104,105),
            (104,105,102,103),(102,102,100,102)])
        gap=gap_lifecycle(history,TICK,as_of=history[-1].end)[0]
        self.assertEqual(gap['status'],'CONSUMED')
        self.assertEqual(gap['cumulative_range_overlap'],D(1))
        self.assertEqual(gap['mitigation_fraction_max_bar_overlap'],D(2)/3)
        self.assertIsNone(gap['intrabar_execution'])

    def test_latest_closed_extension_stays_early_with_predeclared_4h_anchor(self):
        start=START-START%86400
        history=bars([(100,101,99,100)]*16+[(100,111,99,110)],tf='4h',start=start)
        balance=(ref(history,lo=98,hi=98,side=-1,kind='RANGE_BOTTOM'),
                 ref(history,lo=102,hi=102,kind='RANGE_TOP'))
        cutoff=history[-1].end
        absent=value_reversion(history,TICK,balance,latest=True)
        self.assertEqual(absent['details']['reason'],'ANCHOR_CANNOT_SUPPLY_17_CLOSED_BARS')
        result=value_reversion(history,TICK,balance,anchor_ms=history[0].open_ms,
                               anchor_known_at=iso_seconds(start),latest=True)
        self.assertEqual((result['stage'],result['known_at']),('EARLY',cutoff))
        self.assertFalse(result['details']['numerator_centered_on_past_mean'])
        self.assertIsNone(result['details']['z_close_residual'])

    def test_shock_requires_new_progress_after_consecutive_stabilization(self):
        history=bars([(100,101,99,100)]*35+[(100,112,99,110),
            (110,113,109,111),(111,112,109,111),(111,112,98,109),
            (109,112,108,110),(110,112,109,111),(111,114,110,113)])
        h=shock_family(history,TICK)
        kinds=[e['kind'] for e in h['timeline']]
        self.assertEqual(kinds,['POST_SHOCK','SHOCK_EXTENSION_BEFORE_STABILIZATION',
                                'STABILIZATION_RESET','STABILIZATION_CANDIDATE','RENEWED_EXTREME_SECOND_LEG'])
        self.assertEqual(h['details']['consecutive_stable_bars'],0)

    def test_f3_latest_quiet_stage_preserves_actual_reference_availability(self):
        history=bars([(100,108,92,100)]*143+[(100,101,99,100)]*16)
        frozen=ref(history,kind='SWING_HIGH',known=135,lo=101,hi=101,atr=3)
        early=compression_family(history,TICK,[frozen],latest=True)
        self.assertEqual((early['stage'],early['direction']),('EARLY',0))
        self.assertTrue(early['details']['reference_available_at_formation'])
        late=replace(frozen,available_at=history[-1].end)
        historical=compression_family(history,TICK,[late],latest=True)
        self.assertFalse(historical['details']['reference_available_at_formation'])
        self.assertEqual(historical['available_at'],history[-1].end)
        self.assertEqual(historical['reference_id'],early['reference_id'])

    def test_family_rivals_share_same_reclaim_citation(self):
        from researcher.family_engine import evaluate_families
        history=bars([(99,100,98,99),(99,102,98,99),(99,101,92,93),
            (93,94,92,93),(99,103,98,102),(102,103,101,102),(102,103,101,102)])
        frozen=ref(history)
        result={h['family']:h for h in evaluate_families(history,TICK,cutoff=history[-1].end,
            as_of=history[-1].end,references=(frozen,)) if h['reference_id']==frozen.id}
        reversal,rebreak=result['F4'],result['F5']
        reclaim=lambda row:next(e for e in row['timeline'] if e['kind']=='RECLAIM')
        self.assertEqual(reclaim(reversal)['id'],reclaim(rebreak)['id'])
        self.assertEqual((reversal['stage'],rebreak['stage']),('INVALIDATED','CONFIRMED'))
        self.assertEqual((reversal['direction'],rebreak['direction']),(-1,1))

        from researcher.method_engine import evaluate_methods
        at=history[-1].end
        member=replace(instrument(frozen.native_symbol),captured_at_utc=at)
        facts={b.id:Fact(b.id,member,'SELECTED_CLOSED_BAR',{'close':b.close},'USDT_PER_BASE',
            b.timeframe,b.end,b.end,b.end,b.end,'TEST_BARS','TEST_HASH',
            'EXACT_REPORTED',True,'QUALIFIED','SYNTHETIC',86400) for b in history}
        methods=evaluate_methods(history,TICK,cutoff=at,as_of=at,references=(frozen,),families=result.values())
        cards,references,_=formation_cards({'families':result.values(),'methods':methods},member,facts,
            cutoff=at,as_of=at,mode='SYNTHETIC')
        report={'shortlist':[{'card_id':c.id,'room':{}} for c in cards],
            'mode':'SYNTHETIC','completed_at_utc':at}
        export=json.loads(encode(make_export(report,cards,facts,references,shared_evidence=True)))
        self.assertEqual(len(export['graphs']),1)
        self.assertEqual([encode(c) for c,_,_ in decode_export(export)],[encode(c) for c in cards])

    def test_completed_parent_selected_before_child_outcomes(self):
        parent_bars=flat(18,tf='4h')
        parent=parent_bars[16]
        selection=parent.end
        child=bars([(100,105,99,100),(100,101,94,95)],
                   tf='15m',start=parent.end_ms//1000)
        selected=select_crt_parent(parent_bars,selection_known_at=selection,
            cutoff=child[-1].end,as_of=child[-1].end,tick=TICK,
            native_symbol=parent.native_symbol,source_complete=True)
        self.assertEqual(selected['parent_bar_id'],parent.id)
        outcome=crt(selected['reference'],child,as_of=child[-1].end)
        self.assertEqual(outcome['details']['observation_timeframe'],'15m')
        self.assertTrue(all(e['reference_id']==selected['reference'].id for e in outcome['timeline']))
        self.assertTrue(all(utc(e['occurred_from'])>=utc(selection) for e in outcome['timeline']))

    def test_profile_first_trade_before_receipt_is_historical(self):
        profile=true_profile(tape([1,10,1]),width=D(1))
        later=tape([1,1],prices=[101,110],start=START+60)
        late=replace_timestamp(profile, later.received_at)
        row=first_profile_revisit(late,later)
        self.assertEqual(row['status'],'HISTORICAL_FIRST_REVISIT_BEFORE_PROFILE_AVAILABLE')
        self.assertFalse(row['profile_available_before_revisit'])

    def test_provider_derivative_units_keep_observed_point_separate(self):
        point=derivatives_observation(derivatives(),instrument=members()['ETHUSDT'],
            received_at=RECEIVED,source_hash='A'*64)
        self.assertEqual(point['funding']['current'],D('.0001'))
        self.assertEqual(point['funding']['current_percent'],D('.01'))
        self.assertEqual(point['funding']['interval_seconds'],28800)
        self.assertEqual(point['provider_basis_fraction'],D('-.0003'))
        self.assertIsNone(point['aligned_mark_index_basis'])
        self.assertIsNone(point['funding']['last_settled_at'])


def replace_timestamp(profile, at):
    return {**profile,'received_at':at,'available_at':at}


class ResearchInclusion(unittest.TestCase):
    def test_benchmarks_independent_references_timeframes_and_no_quote_gate(self):
        cards=[];facts={};references=[]
        for name,tf in [('BTCUSDT','4h'),('BTCUSDT','1h'),('ETHUSDT','15m')]:
            width=WIDTHS[tf]
            start=START-START%14400
            at=iso_seconds(start+48*3600)
            length=48*3600//width
            history=bars([(99,100,98,99),(100,102,98,99),
                (99,100,91,92)]+[(90,91,89,90)]*(length-3),tf=tf,start=start,name=name)
            member=replace(instrument(name),captured_at_utc=at)
            for bar in history:
                facts[bar.id]=Fact(bar.id,member,'SELECTED_CLOSED_BAR',{'close':bar.close},'USDT_PER_BASE',
                    tf,bar.end,bar.end,bar.end,bar.end,'TEST_BARS','TEST_HASH',
                    'EXACT_REPORTED',True,'QUALIFIED','SYNTHETIC',7*86400)
            for index in range(3):
                r=ref(history,lo=100,hi=100,atr=1)
                r=replace(r,origin=f'TEST_{index}',dependency_ids=tuple(b.id for b in history[:index+3]))
                result=boundary_events(r,history,as_of=at)
                fid='CAUSAL_'+r.id
                facts[fid]=Fact(fid,member,'CAUSAL_SEQUENCE',True,'BOOLEAN',tf,at,at,at,at,
                    'TEST_BARS','TEST_HASH','EXACT_REPORTED',True,'TRIAL','SYNTHETIC',7200)
                cards.append(boundary_card(r,result,cutoff=at,evidence_ids=(fid,),primary_family='F4',
                    mode='SYNTHETIC'))
                references.append(r)
        reviews=[review_card(c,facts,[r for r in references if r.native_symbol==c.native_symbol],as_of=at)
                 for c in cards]
        rows,dispositions=conditional_research(reviews,cards,facts,references,as_of=at)
        self.assertEqual(len(rows),9,dispositions)
        self.assertEqual({(r['instrument'],r['reference']['timeframe']) for r in rows},
                         {('BTCUSDT','4h'),('BTCUSDT','1h'),('ETHUSDT','15m')})
        self.assertTrue(all(r['current_spread_bps'] is None and r['current_price'] is None for r in rows))
        self.assertTrue(all(r['economics']['status']=='ECONOMICS_UNKNOWN' for r in rows))
        self.assertTrue(all(r['event_age_seconds']>15*3600 for r in rows))
        self.assertTrue(any(r['distance_atr_at_verification']>4 for r in rows))
        self.assertTrue(all(r['independent_confirmation_count'] is None for r in rows))
        grouped=active_coin_watches(reviews,as_of=at)
        self.assertEqual(sum(1+len(group['alternatives']) for group in grouped),9)
        export=make_export({'shortlist':rows,'mode':'SYNTHETIC','completed_at_utc':at},
                           cards,facts,references,shared_evidence=True)
        hydrated=decode_export(export)
        self.assertEqual(len(hydrated),9)
        for original,(decoded,evidence,_) in zip(cards,hydrated):
            self.assertEqual(decoded.reference.dependency_ids,original.reference.dependency_ids)
            self.assertTrue(set(original.reference.dependency_ids)<=evidence.keys())
        self.assertEqual(len(export['dependency_paths']),3)
        self.assertTrue(all('evidence' not in packet for packet in export['research_handoffs']))
        self.assertLess(len(export['evidence_index']),sum(len(evidence) for _,evidence,_ in hydrated))

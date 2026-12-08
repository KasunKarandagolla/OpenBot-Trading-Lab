import copy
import json
import unittest
from dataclasses import replace
from pathlib import Path

from researcher.contracts import ContractError
from researcher.method_engine import analyze_specialist_envelope
from researcher.specialists import AggregateBinWindow, SpecialistEnvelope, basis_aggregate_bins, footprint
from researcher.query_planner import QueryPlanner, ResearchSources
from researcher.replay import synthetic_6b


def fixture():
    return {'symbol':'XVSUSDT','exchange':'binance','market':'futures',
        'evidenceType':'executed_trades','units':{'volume':'base asset'},
        'candle':{'open':'2026-12-05T07:39:00Z','close':'2026-12-05T07:40:00Z','complete':True,'timeframe':'1m'},
        'from':'2026-12-05T07:39:01Z','to':'2026-12-05T07:40:00Z',
        'dataAvailable':True,'coverageComplete':True,'capped':False,
        'levelsShown':3,'levelsTotal':3,'bucketSize':1,'buyVolume':6,'sellVolume':3,'delta':3,
        'footprint':[{'price':1,'buy':1,'sell':0,'delta':1},
                     {'price':2,'buy':2,'sell':1,'delta':1},
                     {'price':3,'buy':3,'sell':2,'delta':1}]}


def adapt(data):
    api,_,_,_,_=synthetic_6b()
    instrument=replace(api.instruments[0],native_symbol='XVSUSDT',captured_at_utc='2026-12-05T07:41:00Z')
    return basis_aggregate_bins(data,instrument=instrument,timeframe='1m',start='2026-12-05T07:39:00Z',
        end='2026-12-05T07:40:00Z',received_at='2026-12-05T07:41:00Z',
        source_hash='fixture-hash',width='1',origin='0',mode='SYNTHETIC')


class AggregateBinTests(unittest.TestCase):
    def test_retained_btc_response_reaches_existing_footprint_consumer(self):
        retained=json.loads((Path(__file__).parent/'fixtures/track_b_orderflow_btc.json').read_text(encoding='utf8'))
        data=json.loads(retained['response_text'])
        api,_,_,_,_=synthetic_6b()
        # Synthetic identity is used only to exercise the offline reducer;
        # this fixture does not establish an authentic exchange inventory.
        instrument=replace(api.instruments[0],native_symbol='BTCUSDT',captured_at_utc='2026-12-05T07:15:00Z')
        bins=basis_aggregate_bins(data,instrument=instrument,timeframe='1m',start=data['candle']['open'],end=data['candle']['close'],
            received_at='2026-12-05T07:15:00Z',source_hash=retained['response_sha256'],width='20',origin=0)
        envelope=SpecialistEnvelope(bins.native_symbol,bins.venue,bins.contract_type,'EXECUTED_BASE',
            bins.start,bins.end,bins.end,bins.available_at,bins.received_at,bins.source_hash,
            bins.coverage,bins.mode,{'tape':bins,'width':'20'})
        result=analyze_specialist_envelope('M22',envelope,as_of=bins.received_at)
        self.assertEqual(result['status'],'COMPUTED')
        self.assertEqual(len(bins.bins),15)
        self.assertEqual(str(result['value']['buy_volume']),'333.171')
        self.assertEqual(str(result['value']['sell_volume']),'702.435')
        self.assertEqual(result['value']['source_hash'],retained['response_sha256'])
        self.assertEqual(result['value']['chronology'],'NOT_AVAILABLE_FROM_AGGREGATE_BINS')

    def test_retained_xvs_coarser_caller_grid_cannot_hide_missing_adjacency(self):
        retained=json.loads((Path(__file__).parent/'fixtures/track_b_orderflow_xvs.json').read_text(encoding='utf8'))
        data=json.loads(retained['response_text'])
        api,_,_,_,_=synthetic_6b()
        instrument=replace(api.instruments[0],native_symbol='XVSUSDT',captured_at_utc='2026-12-05T07:41:43Z')
        with self.assertRaisesRegex(ContractError,'AGGREGATE_BIN_WIDTH_MISMATCH'):
            basis_aggregate_bins(data,instrument=instrument,timeframe='1m',start=data['candle']['open'],end=data['candle']['close'],
                received_at='2026-12-05T07:41:43Z',source_hash=retained['response_sha256'],width='0.001',origin=0)
        with self.assertRaisesRegex(ContractError,'AGGREGATE_BIN_ADJACENCY_UNKNOWN'):
            basis_aggregate_bins(data,instrument=instrument,timeframe='1m',start=data['candle']['open'],end=data['candle']['close'],
                received_at='2026-12-05T07:41:43Z',source_hash=retained['response_sha256'],width='0.0002',origin=0)

    def test_existing_specialist_path_uses_bins_without_tape_chronology(self):
        bins=adapt(fixture())
        envelope=SpecialistEnvelope(bins.native_symbol,bins.venue,bins.contract_type,'EXECUTED_BASE',
            bins.start,bins.end,bins.end,bins.available_at,bins.received_at,bins.source_hash,
            bins.coverage,bins.mode,{'tape':bins,'width':1})
        result=analyze_specialist_envelope('M22',envelope,as_of=bins.received_at)
        self.assertEqual(result['status'],'COMPUTED')
        self.assertEqual(result['source_envelope']['source_hash'],'fixture-hash')
        self.assertNotIn('trades',bins.__dict__)

    def test_tape_complete_does_not_overrule_missing_displayed_bins(self):
        data=fixture();data['levelsTotal']=4
        with self.assertRaisesRegex(ContractError,'AGGREGATE_BINS_INCOMPLETE'):adapt(data)

    def test_bin_contents_are_immutable_after_validation(self):
        bins=adapt(fixture()); original=bins.id
        with self.assertRaises(TypeError):
            bins.bins[0][1]=2
        self.assertEqual(original,bins.id)
        self.assertTrue(footprint(bins,width=1)['aggregate_bin_id'])

    def test_direct_bin_contract_cannot_bypass_provider_width(self):
        with self.assertRaisesRegex(ContractError,'AGGREGATE_BIN_SCOPE_OR_TIME'):
            AggregateBinWindow('XVSUSDT','BINANCE_USDM','LINEAR_USDT_PERPETUAL',
                '2026-12-05T07:39:00Z','2026-12-05T07:40:00Z','2026-12-05T07:41:00Z',
                '2026-12-05T07:41:00Z','fixture-hash','COMPLETE','SYNTHETIC',1,0,
                {1:{'BUY':1,'SELL':0}},'1m',2,'2026-12-05T07:39:01Z','2026-12-05T07:40:00Z')

    def test_offline_evidence_reaches_question_driven_specialist_consumer(self):
        bins=adapt(fixture())
        envelope=SpecialistEnvelope(bins.native_symbol,bins.venue,bins.contract_type,'EXECUTED_BASE',
            bins.start,bins.end,bins.end,bins.available_at,bins.received_at,bins.source_hash,
            bins.coverage,bins.mode,{'tape':bins,'width':1})
        api,_,_,_,_=synthetic_6b()
        instrument=replace(api.instruments[0],native_symbol=bins.native_symbol,captured_at_utc=bins.received_at)
        cert={'mode':'SYNTHETIC','venue':'BINANCE_USDM','authorized_read_only':True,'rights_verified':True,
            'oracle_receipt_hash':'SYNTHETIC_TEST_ONLY','source_id':'SYNTHETIC_BINS',
            'exact_contracts':[bins.native_symbol],'timeframes':['1m'],'families':['F4'],
            'methods':['M22'],'packs':[],'formation_causality_verified':True,
            'valid_from':bins.start,'valid_until':'2026-12-05T08:00:00Z'}
        nomination={'envelope':envelope,'source_id':'SYNTHETIC_BINS','method_id':'M22',
            'family':'F4','timeframe':'1m','question':'Does executed flow support the boundary question?'}
        sources=ResearchSources(mode='SYNTHETIC',certificates=[cert],nominations=[nomination])
        accepted,faults=sources.independent(as_of=bins.received_at,eligible={bins.native_symbol:instrument})
        self.assertFalse(faults);self.assertEqual(len(accepted),1)
        origin={'id':'row','citations':{'evidence':{}},'native_symbol':bins.native_symbol,
                'timeframe':'1m','cutoff':bins.end}
        hypothesis={'row_id':'row','support':['evidence'],'method':'M22','family':'F4',
                    'question':'CHECK_SOURCE_FIDELITY','objective':'TEST_FORMATION'}
        result=QueryPlanner().opportunity(hypothesis,origin,start=bins.start,as_of=bins.received_at,
            adapter=None,specialist=sources.method_observations)
        self.assertEqual(result['status'],'VERIFIED_SOURCE_OBSERVATION')
        self.assertEqual(result['fact'].response_hash,'fixture-hash')
        wrong={**nomination,'timeframe':'1h'}
        badcert={**cert,'timeframes':['1h']}
        wrong_sources=ResearchSources(mode='SYNTHETIC',certificates=[badcert],nominations=[wrong])
        self.assertFalse(wrong_sources.independent(as_of=bins.received_at,eligible={bins.native_symbol:instrument})[0])
        with self.assertRaisesRegex(ContractError,'SPECIALIST_ENVELOPE_SCOPE_OR_TIME'):
            replace(envelope,source_hash='unrelated-root')

    def test_bad_grid_totals_identity_and_live_scope_are_rejected(self):
        for mutate in (lambda d:d['footprint'][1].update(price=1),
                       lambda d:d['footprint'][1].update(price=100000000),
                       lambda d:d['candle'].update(timeframe='5m'),
                       lambda d:d.update(to='2026-12-05T07:40:01Z'),
                       lambda d:d.update(buyVolume=999),
                       lambda d:d.update(symbol='BTCUSDT')):
            data=copy.deepcopy(fixture());mutate(data)
            with self.assertRaises(ContractError):adapt(data)
        api,_,_,_,_=synthetic_6b()
        instrument=replace(api.instruments[0],native_symbol='XVSUSDT',captured_at_utc='2026-12-05T07:41:00Z')
        # LIVE is a scope label, not an arithmetic relaxation: the same complete
        # displayed tape is accepted, but an unverified instrument is not.
        live=basis_aggregate_bins(fixture(),instrument=instrument,timeframe='1m',start='2026-12-05T07:39:00Z',
            end='2026-12-05T07:40:00Z',received_at='2026-12-05T07:41:00Z',
            source_hash='fixture-hash',width=1,origin=0,mode='LIVE')
        self.assertEqual(live.mode,'LIVE');self.assertEqual(live.coverage,'COMPLETE')
        incomplete=copy.deepcopy(fixture());incomplete.update(capped=True)
        with self.assertRaisesRegex(ContractError,'AGGREGATE_BINS_INCOMPLETE'):
            basis_aggregate_bins(incomplete,instrument=instrument,timeframe='1m',start='2026-12-05T07:39:00Z',
                end='2026-12-05T07:40:00Z',received_at='2026-12-05T07:41:00Z',
                source_hash='fixture-hash',width=1,origin=0,mode='LIVE')
        with self.assertRaisesRegex(ContractError,'AGGREGATE_FLOW_INSTRUMENT_UNVERIFIED'):
            basis_aggregate_bins(fixture(),instrument=replace(instrument,identity_status='UNVERIFIED'),timeframe='1m',
                start='2026-12-05T07:39:00Z',end='2026-12-05T07:40:00Z',
                received_at='2026-12-05T07:41:00Z',source_hash='fixture-hash',width=1,origin=0)


if __name__=='__main__':unittest.main()

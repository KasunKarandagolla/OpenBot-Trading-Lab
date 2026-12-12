from dataclasses import replace
from decimal import Decimal as D
import unittest
from unittest.mock import Mock

from researcher.contracts import ContractError, utc
from researcher.core import make_pack, local_precursors
from researcher.discovery import scan_market_research
from researcher.numerics import Bar, confirmed_swings
from researcher.observations import WIDTHS, iso_seconds
from researcher.query_planner import ResearchSources
from researcher.resource_planner import DISCOVERY_TIMEFRAMES, plan_resources
from researcher.screening import PartitionEngine, RequestBudget, closed_cutoff, normalize_screen
from researcher.structures import ResearchLedger, swing_references
from researcher.transport import ProviderError, PublicHTTP
from test_session5 import AT, FakeAPI, FakeClient, instrument


def response(names, pack, cutoff, missing=()):
    """Hand-picked export scalars and counters. No production formula evaluation."""
    rules=[{'id': label, 'left': {'kind': 'formula', 'expression': expression},
            'operator': 'atOrAbove', 'right': {'kind': 'constant', 'value': 0}}
           for label, expression, _, _ in pack.columns]
    rows=[]
    for n in names:
        readings=[{'ruleId':label,'left': {'close':10000000000,'progress16':101000000,
            'quiet_percentile':10000000,'displacement':350000000}.get(label,100000000),
            'right':0,'matched':True}
            for label, *_ in pack.columns if (n,label) not in missing]
        rows.append({'symbol':n,'last':100,'observationTime':int(utc(cutoff).timestamp())-WIDTHS[pack.timeframe],
                     'values':readings})
    count=len(rows)
    return {'exchange':'binance','market':'futures','quote':'USDT','timeframe':pack.timeframe,
            'truncated':False,'screened':count,'returned':count,'matched':count,
            'evaluated':count,'couldNotEvaluate':0,'results':rows,'rules':rules},{
            'received_at_utc':AT,'response_sha256':'FIXTURE_RESPONSE','schema_sha256':'FIXTURE_SCHEMA',
            'response_bytes':100,'elapsed_ms':1}


class CausalAvailability(unittest.TestCase):
    def test_pivot_and_atr_use_distinct_dependency_sets_on_every_timeframe(self):
        for tf,width in WIDTHS.items():
            with self.subTest(tf=tf):
                first=1768867200
                history=[]
                for i in range(22):
                    end=iso_seconds(first+(i+1)*width)
                    history.append(Bar('AAAUSDT',tf,(first+i*width)*1000,D(100),
                        D(130 if i==15 else 101),D(99),D(100),D(1),D(100),D(0),D(0),1,
                        'SYNTHETIC',end,available_at=end))
                formed=history[14].end
                confirmation=history[17].end
                left_delay=history[19].end
                atr_delay=history[20].end
                base=next(r for r in swing_references(history,D('.01'),as_of=history[-1].end) if r.created_at==formed)
                late=list(history)
                late[13]=replace(late[13],received_at=left_delay,available_at=None)
                late[0]=replace(late[0],received_at=atr_delay,available_at=atr_delay)
                pivot=next(s for s in confirmed_swings(late) if s['index']==15)
                self.assertEqual((pivot['formed_at'],pivot['known_at'],pivot['available_at']),
                                 (formed,confirmation,left_delay))
                self.assertEqual(pivot['availability_basis'],'CONSERVATIVE_KNOWN_BY')
                with self.assertRaisesRegex(ContractError,'MISSING_OR_MISALIGNED_BARS'):
                    swing_references(late,D('.01'),as_of=confirmation)
                ref=next(r for r in swing_references(late,D('.01'),as_of=late[-1].end) if r.created_at==formed)
                self.assertEqual((ref.id,ref.known_at,ref.available_at),(base.id,confirmation,atr_delay))
                self.assertIn(history[0].id,ref.dependency_ids)
                with self.assertRaisesRegex(ContractError,'MISSING_OR_MISALIGNED_BARS'):
                    confirmed_swings(late[:13]+late[14:])
                self.assertFalse(any(s['index']==15 for s in confirmed_swings(late[:17])))
                ledger=ResearchLedger(':memory:')
                try:
                    legacy=replace(base,dependency_ids=())
                    ledger.record(legacy,(),cutoff=late[-1].end)
                    frozen=ledger.freeze_reference(ref)
                    ledger.record(frozen,(),cutoff=late[-1].end)
                    self.assertEqual((frozen.id,frozen.available_at),(base.id,atr_delay))
                    self.assertEqual(ledger.freeze_reference(legacy).available_at,confirmation)
                finally:ledger.close()


class ScalarCoverage(unittest.TestCase):
    def setUp(self):
        self.pack=make_pack('4h',('AAAUSDT','BBBUSDT'),('close','quiet_percentile','displacement'))
        self.cutoff=closed_cutoff(AT,'4h')
        self.names=self.pack.supported_symbols
        self.instruments={n:instrument(n) for n in self.names}

    def normalize(self,data,meta):
        return normalize_screen(self.names,data,meta,pack=self.pack,instruments=self.instruments,cutoff=self.cutoff)

    def test_registered_quietness_reaches_all_comparisons_only_with_warmup(self):
        from researcher.pack_contracts import make_remote_pack
        from researcher.research_evidence import COMPARISON_FIELDS, comparison_measurement, qualify_screen_reading
        from researcher.research_loop import EvidenceIndex

        units, _ = COMPARISON_FIELDS['quiet_percentile']
        for tf in DISCOVERY_TIMEFRAMES:
            with self.subTest(timeframe=tf):
                pack = make_remote_pack('CORE_' + tf.upper(), self.names)
                cutoff = closed_cutoff(AT, tf)
                data, meta = response(self.names, pack, cutoff)
                data['results'][0]['closedBars'] = 159
                _, observations = normalize_screen(self.names,data,meta,pack=pack,
                                                    instruments=self.instruments,cutoff=cutoff)
                index = EvidenceIndex()
                for row in observations:
                    if row['measurement_id'] != 'quiet_percentile':
                        continue
                    row = qualify_screen_reading(row)
                    name = row['instrument']['native_symbol']
                    self.assertEqual(row['units'], units)
                    self.assertEqual(row['complete'], name == 'AAAUSDT')
                    eid = index.add('SCALAR', name, tf, cutoff, row,
                        numbers={'quiet_percentile':{'value':row['value'], 'units':row['units']}},
                        qualification='QUALIFIED' if row['complete'] else 'PROVIDER_REPORTED',
                        available_at=AT)
                    broad = {'symbol':name,'timeframe':tf,'cutoff':cutoff,
                             'payload':{'field_ids':{'quiet_percentile':eid}}}
                    entry = comparison_measurement(index.items, broad, 'quiet_percentile', AT)
                    self.assertEqual(entry is not None, name == 'AAAUSDT')

    def test_partial_row_and_young_history_keep_independent_measurements(self):
        data,meta=response(self.names,self.pack,self.cutoff,{('AAAUSDT','quiet_percentile')})
        data['results'][1]['closedBars']=17
        receipt,values=self.normalize(data,meta)
        self.assertEqual(receipt.evaluated_symbols,())
        self.assertEqual(receipt.field_failures['quiet_percentile'],
            {'AAAUSDT':'MEASUREMENT_UNAVAILABLE','BBBUSDT':'INSUFFICIENT_HISTORY'})
        self.assertEqual({(x['instrument']['native_symbol'],x['measurement_id'],x['value']) for x in values},
            {(n,label,value) for n in self.names for label,value in [('close',D(100)),('displacement',D('3.5'))]})
        self.assertTrue(all(not x['complete'] for x in values))

    def test_reject_identity_cutoff_units_and_truncation_without_inference(self):
        data,meta=response(('AAAUSDT','FILLERUSDT'),self.pack,self.cutoff)
        data['results'][0]['values'][0]['units']='WRONG_UNIT'
        receipt,values=self.normalize(data,meta)
        self.assertEqual(receipt.returned_symbols,('AAAUSDT',))
        self.assertEqual(receipt.filler_symbols,('FILLERUSDT',))
        self.assertEqual(receipt.failed_symbols['BBBUSDT'],'MISSING_ID_NO_EVALUATION_PROOF')
        self.assertEqual(receipt.field_failures['close']['AAAUSDT'],'MEASUREMENT_UNIT_MISMATCH')
        self.assertNotIn('close',{x['measurement_id'] for x in values})
        for key,value in [('market','spot'),('timeframe','1h')]:
            with self.assertRaisesRegex(ContractError,'SCREEN_SCOPE_MISMATCH'):
                self.normalize({**data,key:value},meta)
        receipt,values=self.normalize({**data,'truncated':True,'evaluated':200,'screened':200,'matched':200},meta)
        self.assertTrue(receipt.truncated)
        self.assertEqual(values,[])
        receipt,values=self.normalize(data,meta)  # A healthy result stays usable.
        self.assertEqual(len(values),2)
        with self.assertRaisesRegex(ContractError,'DUPLICATE_PROVIDER_ROW'):
            self.normalize({**data,'results':[data['results'][0]]*2},meta)
        data['results'][0]['observationTime']-=WIDTHS['4h']
        stale,values=self.normalize(data,meta)
        self.assertEqual(stale.field_failures['displacement']['AAAUSDT'],'STALE_SOURCE_CUTOFF')
        self.assertEqual(values,[])

    def test_local_short_history_preserves_exact_available_values(self):
        bars,source=FakeAPI().klines(instrument('AAAUSDT'),timeframe='4h',cutoff=self.cutoff,bars=17)
        fields={o['measurement_id']:o for o in local_precursors(bars,instrument('AAAUSDT'),source,
                                      ('close','quiet_percentile','progress16'))}
        self.assertEqual(fields['close']['value'],D('99.8'))
        self.assertIsNone(fields['close']['available_at_utc'])
        self.assertEqual(fields['close']['known_at_utc'],AT)
        self.assertEqual(fields['quiet_percentile']['fault_code'],'INSUFFICIENT_HISTORY')
        self.assertEqual(fields['progress16']['value'],D('99.8')/D('99.4'))


class Acquisition(unittest.TestCase):
    def test_new_live_scope_needs_its_own_schema_formula_and_exact_contract(self):
        at=AT
        cutoff=closed_cutoff(at,'4h')
        certificate={'mode':'LIVE','venue':'BINANCE_USDM','authorized_read_only':True,
            'rights_verified':True,'oracle_receipt_hash':'FIXTURE','source_id':'BASIS',
            'environment':'CODEX_LOCAL','independent_numeric_oracle':True,'source_coverage_verified':True,
            'exact_contracts':['AAAUSDT'],'timeframes':['4h'],'valid_from':'2026-01-01T00:00:00+00:00',
            'valid_until':'2026-02-01T00:00:00+00:00','packs':['CORE_4H'],'formation_causality_verified':True}
        def allowed(cert, name='AAAUSDT', timeframe='4h', schema='new-schema', formula='new-formula'):
            source=ResearchSources(mode='LIVE',certificates=[cert])
            return source.qualified_pack('CORE_4H',name,timeframe,cutoff,as_of=at,
                schema_hash=schema,contract_hash=formula)
        self.assertFalse(allowed(certificate))
        bound={**certificate,'screen_schema_sha256':'new-schema','pack_contract_hashes':{'CORE_4H':'new-formula'}}
        self.assertTrue(allowed(bound))
        self.assertFalse(allowed(bound,timeframe='1h'))
        self.assertFalse(allowed(bound,name='BBBUSDT'))
        self.assertFalse(allowed(bound,schema='old-schema'))
        self.assertFalse(allowed(bound,formula='old-formula'))

    def test_budget_interleaves_before_optional_and_admits_no_expired_operation(self):
        names=('AAAUSDT','BBBUSDT','CCCUSDT')
        inv=FakeAPI(names=names).inventory()
        timeframes=DISCOVERY_TIMEFRAMES
        at=[0]
        calls=[]
        class Source:
            def screen(self,names,pack):
                calls.append((pack.timeframe,names))
                at[0]+=1
                return response(names,pack,closed_cutoff(AT,pack.timeframe))
        packs=[make_pack(tf,names,('close',)) for tf in timeframes]
        engine=PartitionEngine(Source(),RequestBudget(clock=lambda:at[0],interval_seconds=0,
            runtime_remaining=lambda:3-at[0]),partition_size=1)
        results=engine.run_interleaved(inv,packs,{tf:closed_cutoff(AT,tf) for tf in timeframes})
        self.assertEqual(calls,[(tf,('AAAUSDT',)) for tf in timeframes])
        self.assertTrue(all(results[tf]['evaluated_symbols']==['AAAUSDT'] for tf in timeframes))
        self.assertTrue(all(results[tf]['not_requested_symbols']==list(names[1:]) for tf in timeframes))
        plan=plan_resources(names,cap=3,partition_size=1,qualified_packs=[f'CORE_{tf.upper()}' for tf in timeframes])
        self.assertEqual([p['logical_calls_planned'] for p in plan['packs'] if p['required']],[1,1,1])
        opener=Mock()
        with self.assertRaisesRegex(ProviderError,'RUN_ABSOLUTE_RUNTIME_LIMIT'):
            PublicHTTP(opener=opener,runtime_remaining=lambda:0).request('binance_inventory')
        until=iter((.1,0))
        transport=PublicHTTP(opener=opener,runtime_remaining=lambda:next(until))
        with self.assertRaisesRegex(ProviderError,'RUN_ABSOLUTE_RUNTIME_LIMIT'):
            transport.request('binance_inventory')
        self.assertEqual(transport.receipts,[])
        self.assertEqual(transport.remaining,8)
        opener.open.assert_not_called()

    def test_denial_stops_all_basis_partitions(self):
        inv=FakeAPI().inventory()
        class Source:
            calls=0
            def screen(self, *_):
                self.calls+=1
                raise ProviderError('HTTP_451')
        source=Source()
        engine=PartitionEngine(source,RequestBudget(interval_seconds=0),partition_size=1,transient_recovery=True)
        results=engine.run_interleaved(inv,[make_pack(tf,inv.symbols,('close',)) for tf in DISCOVERY_TIMEFRAMES],
            {tf:closed_cutoff(AT,tf) for tf in DISCOVERY_TIMEFRAMES})
        self.assertEqual(source.calls,1)
        self.assertTrue(all(not r['evaluated_symbols'] for r in results.values()))

    def test_ordinary_discovery_and_deeper_routes_for_each_interval(self):
        class Source:
            def __init__(self):self.calls=[]
            def screen(self,names,pack):
                self.calls.append((pack.timeframe,names))
                return response(names,pack,closed_cutoff(AT,pack.timeframe))
        source=Source()
        api=FakeAPI(names=('AAAUSDT','BBBUSDT'))
        api.http.request=Mock(side_effect=ProviderError('ROUTE_DISABLED'))
        def execute(certificates=()):
            return scan_market_research(api=api,client=FakeClient(),clock=lambda:AT,ledger_path=':memory:',
                mode='SYNTHETIC',sources=ResearchSources(mode='SYNTHETIC',screen_source=source,certificates=certificates))
        result=execute()
        self.assertEqual({tf for tf,_ in source.calls},{'15m','1h'})
        broad={p['timeframe']:p for p in result['packs']}
        self.assertEqual(set(broad),{'15m','1h','4h'})
        self.assertEqual(broad['4h']['source_id'],'OFFICIAL_BINANCE_SELECTED_CANDLES')
        self.assertIn('AAAUSDT',broad['4h']['local_complement_symbols'])
        self.assertEqual(broad['15m']['complete_analytical_pack_symbols'],[])
        self.assertEqual({p['timeframe'] for p in result['selected_research'] if p['native_symbol']=='AAAUSDT'},set(broad))
        self.assertEqual(result['coverage']['full_core_evaluated'],0)
        source.calls.clear()
        certificate={'mode':'SYNTHETIC','venue':'BINANCE_USDM','authorized_read_only':True,
            'rights_verified':True,'oracle_receipt_hash':'FIXTURE','source_id':'BASIS',
            'exact_contracts':api.names,'timeframes':['4h'],'valid_from':'2026-01-01T00:00:00+00:00',
            'valid_until':'2026-02-01T00:00:00+00:00','packs':['CORE_4H'],'formation_causality_verified':True}
        qualified=execute((certificate,))
        self.assertEqual({tf for tf,_ in source.calls},set(broad))
        self.assertEqual({p['timeframe'] for p in qualified['selected_research'] if p['native_symbol']=='AAAUSDT'},set(broad))


if __name__=='__main__':
    unittest.main()

"""Production-path negatives for independent G2 review; no live acquisition."""
import json
import sqlite3
from pathlib import Path
import pytest
import structural_evidence as se
from c03_evidence import prepare_manifest
from c03_research import Research
from c04_frozen import FrozenSnapshot
from c04_workspace import C04Workspace
from test_g2_final_integrated_intelligence import _make_bars

def test_unavailable_scope_null_filter_and_receipt_time(tmp_path):
    rows = _make_bars([(100,102,99,101,1000)]*40)
    cutoff = rows[-1]['ct']
    idx = se.build_structural_index({'BTCUSDT':{'1h':rows},'MISSUSDT':{}}, cutoff_ms=cutoff,
            lanes=('1h',), availability_by_symbol_lane={('BTCUSDT','1h'):cutoff+91})
    assert idx['symbols']['BTCUSDT']['1h']['available_ms'] == cutoff+91
    r = se.query_market_structure(idx, lanes=['1h'], filters=[{'field':'latest_break_dir','op':'is_null'}])
    assert r['denominators']['unknown']==1
    assert r['denominators']['total']==2
    ar = se.build_structural_index({'BTCUSDT':{'1h':rows}},cutoff_ms=cutoff,lanes=('1h',),availability_by_symbol_lane={})
    assert ar['symbols']['BTCUSDT']['1h']['available_ms'] is None

def test_forward_close_at_deadline_is_not_executable():
    dt=899999
    out=se.evaluate_temporal_feasibility(decision_ms=dt,expiry_ms=1799999,pending_closed_bars=1,lane='15m')
    assert out['earliest_completion_ms']==1799999 and out['feasible'] is False

def test_same_bar_requires_explicit_request():
    a={'event_id':'a','kind':'range_excursion','confirmed_ms':100,'reference_id':'R'}
    b={'event_id':'b','kind':'reference_reclaim','confirmed_ms':100,'reference_id':'R','same_bar_reclaim':True}
    assert not se._match_event_sequence([a,b],events_spec=[{'kind':'range_excursion'},{'kind':'reference_reclaim'}],same_reference=True)[0]
    assert se._match_event_sequence([a,b],events_spec=[{'kind':'range_excursion'},{'kind':'reference_reclaim','same_bar_reclaim':True}],same_reference=True)[0]

def test_actual_research_cli_state_reopen(tmp_path):
    import comp01_core as core
    rows=_make_bars([(100,102,99,101,1000)]*40)
    cutoff=rows[-1]['ct']
    kl=tmp_path/'kl';kl.mkdir()
    core.save_klines_csv(str(kl/'klines_BTCUSDT_1h.csv'),rows)
    manifest=tmp_path/'manifest.json';prepare_manifest(kl,['BTCUSDT','MISSUSDT'],cutoff,manifest,available_ms=cutoff+10)
    cfg={'manifest':str(manifest),'output_dir':str(tmp_path/'out')}
    r=Research(cfg)
    try:
        triage=r.comparative_triage([{'symbol':'BTCUSDT','lane':'1h'},{'symbol':'MISSUSDT','lane':'1h'}])
        assert triage['entries'][0]['structural_maturity'] is not None
        q=r.query_market_structure(lanes=['1h'])
    finally:r.close()
    r=Research(cfg)
    try:
        assert r.query_market_structure(lanes=['1h'])['handle']==q['handle']
        assert r.candidate_dossier('BTCUSDT',lane='1h')['dossier']['pre_dossier_triage_recorded']
    finally:r.close()
    cfg['structural_index_path']=str(tmp_path/'wrong.json')
    cfg['structural_index_sha256']='0'*64
    r=Research(cfg)
    try:
        with pytest.raises(ValueError,match='binding hash'):r.query_market_structure(lanes=['1h'])
    finally:r.close()

def test_frozen_structure_reads_one_symbol_and_enforces_decision():
    rows=_make_bars([(100,102,99,101,1000)]*40);cutoff=rows[-1]['ct']
    data=se.build_structural_index({'BTCUSDT':{'1h':rows}},cutoff_ms=cutoff,lanes=('1h',),availability_by_symbol_lane={('BTCUSDT','1h'):cutoff+123})
    snap=object.__new__(FrozenSnapshot);snap.cutoff=cutoff;snap.run_id='fixture';snap.digest='fixture';snap.db=sqlite3.connect(':memory:')
    try:
        snap.db.execute('create table kv_evidence(kind text,key text,payload_json text)')
        snap.db.execute('insert into kv_evidence values(?,?,?)',('external','c01_structural_symbol:BTCUSDT',json.dumps({'data':data['symbols']['BTCUSDT']})))
        assert snap.structure('BTCUSDT','1h',decision_ms=cutoff)['lanes']['1h']['quality']=='unavailable'
        assert snap.structure('BTCUSDT','1h',decision_ms=cutoff+123)['lanes']['1h']['quality']!='unavailable'
        ws=object.__new__(C04Workspace);ws.snapshot=snap;ws.structural_index_enabled=False
        assert ws.dispatch('frozen_structure',{'symbol':'BTCUSDT'})['status']=='disabled'
    finally:snap.db.close()

def test_frozen_chart_production_resultstore_envelope(tmp_path):
    # Real EvidenceReader and registry, using the actual C03 ResultStore shape:
    # registry observation clock follows cutoff, source receipt predates it.
    from c04_context import EvidenceReader
    from intelligence_state import make_registry_entry
    from test_gate1_wp03_charts_closure import _FakeSnapshot, _make_bars as chart_bars
    cutoff=1798801734958
    handle='a'*32
    run=tmp_path/'run';run.mkdir()
    path=run/(handle+'.json')
    card={'symbol':'LDOUSDT','lane':'profile','status':'evaluated','quality':'observed_contiguous',
          'availability_known':True,'availability_ms':cutoff-1000,'observation_end_ms':cutoff-2000,
          'profile_available':True,'poc':0.229,'vah':0.231,'val':0.227,
          'levels':[{'price':0.227,'volume':100.0},{'price':0.229,'volume':300.0},{'price':0.231,'volume':150.0}]}
    obj={'handle':handle,'coverage':{'requested':1,'evaluated':1},
         'provenance':{'tool':'collector_cards','arguments':{'lane':'profile','end_ms':cutoff-2000},
                       'cutoff_ms':cutoff,'created_ms':cutoff+5000},
         'rows':[card]}
    path.write_text(json.dumps(obj))
    entry=make_registry_entry(tmp_path,'run',path.name,'collector_cards',cutoff,cutoff+5000)
    reader=EvidenceReader({handle:entry},tmp_path,cutoff+10000)
    assert reader.inspect(handle).get('status')!='unresolved'
    ws=object.__new__(C04Workspace);ws.reader=reader;ws.permitted_handles={handle};ws.decision_ms=cutoff+10000
    ws.snapshot=_FakeSnapshot(cutoff,chart_bars(cutoff-40*3600000,40,step_ms=3600000,base_price=0.228))
    ws.chart_dir=tmp_path/'charts';ws.chart_dir.mkdir()
    ws.context={'candidates':[{'symbol':'LDOUSDT','evidence_handles':[handle]}]}
    res=ws.dispatch('frozen_chart',{'symbol':'LDOUSDT','lane':'1h','bars':40,'enhanced':True})
    assert res['frozen_v4_handles']=={'profile':handle}
    sidecar=json.loads(Path(res['sidecar_path']).read_text())
    assert sidecar['qualification']['profile_qualified'] is True

def test_impossible_sequence_on_actual_draft_validator():
    from test_c04_offline import draft,context,price
    from c04_handover import validate_draft
    d=draft()
    scenario=d['opportunities'][0]['scenarios'][0]
    scenario['entry_sequence']={'stages':[{'id':'first','when':price(op='lt',level=100),'max_wait_ms':3600000},
                                         {'id':'second','when':price(op='gt',level=101),'max_wait_ms':3600000}],
                                'completion_ttl_ms':3600000}
    for stage in scenario['entry_sequence']['stages']:
        stage['when']['binding']={'handle_id':'a'*32,'field':'level','symbol':'EXAMPLEUSDT','lane':'1h'}
    out=validate_draft(d,context())
    assert any('cannot complete before authored expiry' in x for x in out['opportunities'][0]['routing_contract_blockers'])
    d['opportunities'][0]['conditions']['expiry']['at_ms']=8000000
    out=validate_draft(d,context())
    assert not any('cannot complete before authored expiry' in x for x in out['opportunities'][0]['routing_contract_blockers'])

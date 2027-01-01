"""Offline C03 publication and C04 handoff of independently sourced dossiers."""
import json
import hashlib
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import collector_evidence as collector
import comp01_core as core
import intelligence_state as ist
import research_session as rs
from c03_evidence import digest, write_json, write_live_receipt
from c03_research import Research
from c01_c02_context import validate_c03_independent_discovery
from c04_context import EvidenceReader
from c04_orchestrator import prepare_c04_session
from c04_workspace import C04Workspace
from c05_runtime import SharedEvidenceHub
import test_collector_v4_adapter as collector_fixture


def _candidate(opportunity_id, symbol, dossier, handles):
    missing = {'status': 'unavailable', 'reason': 'offline fixture'}
    return {
        'opportunity_id': opportunity_id, 'symbol': symbol, 'horizon': '15m',
        'conditional_direction': 'long', 'thesis': 'A retest may hold.',
        'origin_and_stage': 'closed-bar retest', 'remaining_consequential_question': 'Does the next close hold?',
        'competing_interpretations': ['Reclaim fails.'], 'reconsideration_conditions': ['Break of retest low.'],
        'priority_rationale': 'Retest permits a bounded comparison.', 'nearby_references': [],
        'cluster_ids': [], 'dependency_links': [{'kind': 'benchmark_regime', 'ref': 'BTCUSDT:regime'}],
        'dossier_handles': [dossier],
        'evidence_handles': [dossier, *handles], 'liquidity_positioning_summary': {
            'qv24h_usd': dict(missing, value=None), 'oi_notional': dict(missing, value=None),
            'funding': dict(missing, rate_pct=None, cadence_hours=None),
            'slippage': dict(missing, buy_bps=None, sell_bps=None),
        },
    }


def _stage_c03_run(root, db, end, *, lanes=('15m',), positioning=False):
    run_id = 'research-20261229T180000Z-de120001'
    run = root / 'runs' / run_id
    state_dir = root / 'state'
    research, owner = run / 'research', run / 'owner'
    out, klines = research / 'c03_out', run / 'c01_evidence' / 'klines'
    for directory in (state_dir, out, owner, klines):
        directory.mkdir(parents=True)
    cutoff = end + 60_000 if positioning else end - 1
    symbols = ['BTCUSDT', 'ETHUSDT']
    entries = []
    for symbol in symbols:
        for lane in lanes:
            step = core.IV_MS[lane]
            path = klines / f'klines_{symbol}_{lane}.csv'
            rows = [dict(t=end - (37 - i) * step, ct=end - (36 - i) * step - 1,
                         o=100., h=102., l=99., c=101. if not positioning or i == 36 else 100.,
                         v=10., qv=1010., n=7, tb=6., tq=606.) for i in range(37)]
            core.save_klines_csv(path, rows)
            entries.append(dict(symbol=symbol, lane=lane, file=path.name, sha256=digest(path)))
    manifest = dict(schema='c03-evidence-v1', mode='live_closed', source='binance_usdm_klines',
                    run_id=run_id, cutoff_ms=cutoff, history_root=str(klines), symbols=symbols, entries=entries)
    if positioning:
        manifest['positioning_entries'] = []
        for symbol, lane, expiry in [('BTCUSDT', '1h', 0), ('BTCUSDT', '4h', 0), ('ETHUSDT', '1h', 1)]:
            step = core.IV_MS[lane]
            path = owner / f'{symbol}-{lane}-oi.json'
            write_json(path, [{'timestamp': end - (8 - i + expiry) * step, 'sumOpenInterest': 100 + i, 'symbol': symbol}
                              for i in range(9)])
            manifest['positioning_entries'].append(dict(symbol=symbol, kind='oi', period=lane,
                                                        file=str(path), sha256=digest(path), available_ms=cutoff + 100))
    man_path, rec_path = owner / 'manifest.json', owner / 'acquisition_receipt.json'
    write_json(man_path, manifest)
    write_live_receipt(rec_path, run_id, cutoff, cutoff, cutoff + 500, man_path, manifest)
    for dst in (owner, research):
        (dst / 'MARKET_CONTEXT.md').write_text('Fixture context.\n', encoding='utf-8')
    context_path = owner / 'MARKET_CONTEXT.md'
    cfg = dict(run_id=run_id, output_dir=str(out), manifest=str(man_path), acquisition_receipt=str(rec_path),
               market_context=str(context_path), market_context_sha256=digest(context_path),
               collector_enabled=True, collector_cache_path=str(db), collector_binding=collector.bind(db))
    write_json(owner / 'c03_config.json', cfg)
    write_json(owner / 'state.json', dict(run_id=run_id, cutoff_ms=cutoff, status='c03_ready',
                                        sync_scope='broad', prior_state_revision=0))
    write_json(research / 'intelligence_state_candidate.json', {
        'schema': ist.STATE_SCHEMA, 'revision': 1, 'run_id': run_id,
        'publication_status': 'published', 'scope_executed': 'complete',
        'timestamps': dict(anchor_cutoff_ms=cutoff, last_complete_cutoff_ms=cutoff,
                           latest_live_observation_ms=cutoff + 500, decision_ms=cutoff + 600,
                           published_ms=cutoff + 700),
        'evidence_registry': {}, 'benchmark_state': {}, 'external_clock': [], 'hypotheses': [],
        'continuation_recommendation': {'monitoring_disclaimer': 'Invocation-driven only.'},
    })
    return run_id, run, out, state_dir, cfg, cutoff


def test_adaptive_profile_and_dossier_survive_real_c03_publication_and_c04_handoff(tmp_path):
    base = 1_797_998_400_000
    end = base + 900_000
    db = tmp_path / 'v4.sqlite3'
    collector_fixture._create_v4_db(db, now_ms=end + 1_000)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM profile_rows")
        conn.execute("DELETE FROM receipts WHERE lane='profile'")
        for offset, duration in ((0, 3), (3, 4), (7, 3), (10, 4), (14, 1)):
            collector_fixture.TestCollectorV4Adapter._profile_fragment(conn, base + offset * 60_000, duration)
    run_id, run, out, state_dir, cfg, cutoff = _stage_c03_run(tmp_path, db, end)

    research = Research(cfg)
    try:
        native = research.candidate_dossier('BTCUSDT', '15m')
        prof = research.collector_cards(['BTCUSDT'], 'profile', base, end)
        flow = research.collector_market(base, end, ['BTCUSDT', 'ETHUSDT'])
        absent = research.collector_cards(['ETHUSDT'], 'profile', base, end)
        diagnostic = research.join_results([flow['handle'], prof['handle']])
        profile_row = prof['preview'][0]
        assert profile_row['records'] == 5 and profile_row['status'] == 'evaluated'
        stale = research.store.put([dict(profile_row, status='insufficient', quality='stale')], prof['provenance'])
        mixed = research.candidate_dossier('BTCUSDT', '15m', supporting_handles=[
            prof['handle'], absent['handle'], stale['handle'], diagnostic['handle'], flow['handle'],
        ])
        for field in ('last_close', 'anchored_vwap', 'approx_volume_profile', 'taker_delta_proxy'):
            assert mixed['dossier'][field] == native['dossier'][field]
        assert mixed['dossier']['microstructure_card']['auction_value']['direct_profiles'] == []
        assert mixed['dossier']['supporting_handles'] == []
        assert not research.store.load(mixed['handle'])['provenance'].get('collector_dependency')
        assert research.store.load(diagnostic['handle'])['provenance']['collector_dependency'] is True
        legacy = research.candidate_dossier('ETHUSDT', '15m')
        legacy_row = dict(legacy['dossier'], supporting_handles=[flow['handle']])
        legacy_row['microstructure_card'] = dict(legacy_row['microstructure_card'], supporting_handles=[flow['handle']])
        legacy = research.store.put([dict(legacy_row, status='evaluated')], research.provenance(
            'candidate_dossier', symbol='ETHUSDT', lane='15m', supporting_handles=[flow['handle']],
        ))
        eth_native = research.retain([{'symbol': 'ETHUSDT', 'status': 'evaluated', 'last_close_ms': cutoff}],
                                     'batch_measure', lane='15m')
        mixed_refs = [prof['handle'], absent['handle'], stale['handle'], diagnostic['handle']]
        write_json(out / 'c03_handover.json', {
            'schema': 'openbot-c03-handover-v1.1', 'run_id': run_id, 'cutoff_ms': cutoff,
            'scope': 'complete', 'universe_denominators': {'eligible_coin': 2, 'evaluated_native': 2},
            'priority': [_candidate('native-mixed', 'BTCUSDT', mixed['handle'], mixed_refs),
                         _candidate('legacy-mixed', 'ETHUSDT', legacy['handle'], [eth_native['handle'], flow['handle']])],
            'reserve': [], 'controls': [], 'dependency_clusters': [],
            'wider_evidence_index': {'measurements': eth_native['handle']},
        })
        research.render_report('# C03 fixture', evidence_handles=[mixed['handle'], legacy['handle'], *mixed_refs])
    finally:
        research.close()

    finished = rs.finish(dict(runs_dir=str(run.parent), state_dir=str(state_dir), use_market_cache_v2=True), run_id)
    assert finished['status'] == 'published'
    assert [d['handle'] for d in finished['handover']['qualified_dossiers']] == [mixed['handle']]
    assert len(finished['handover']['dossier_declarations']) == 2
    release = tmp_path / 'release'
    (release / 'runtime').mkdir(parents=True)
    tool = release / 'runtime' / 'c04_tool.py'
    shutil.copyfile(Path(__file__).resolve().parents[1] / 'runtime' / tool.name, tool)
    write_json(release / 'INSTALLED_MANIFEST.json', {'version': 'test', 'files': {'runtime/c04_tool.py': digest(tool)}})
    prepared = prepare_c04_session(runs_dir=run.parent, state_dir=state_dir, run_id=run_id,
                                  c04_root=tmp_path / 'c04', release_dir=release)
    handoff_path = Path(prepared['c04_handoff_path'])
    handoff = json.loads(handoff_path.read_text(encoding='utf-8'))
    invocation = json.loads(Path(prepared['c04_invocation_path']).read_text(encoding='utf-8'))
    assert invocation['context_delivery']['handoff_sha256'] == digest(handoff_path)
    assert invocation['context_delivery']['release_manifest_sha256'] == digest(release / 'INSTALLED_MANIFEST.json')
    assert handoff['boundaries']['execution_authorized'] is False
    assert handoff['candidate_dossier_synthesis']['qualified_dossiers'] == 1
    assert handoff['candidate_dossier_synthesis']['evidence_backed_packets'] == 1
    qualified, fallback = handoff['candidate_dossiers']
    assert qualified['handle'] == mixed['handle']
    assert fallback['packet_kind'] == 'evidence_backed_handover_packet' and fallback['qualified'] is False
    records = {item['handle']: item for item in qualified['collector_supplements']}
    assert records[prof['handle']]['qualified_supporting'] is True
    assert records[prof['handle']]['eligible_authoritative'] is False
    assert records[prof['handle']]['observation_end_ms'] == end
    assert records[prof['handle']]['availability_ms'] == end + 150
    assert records[absent['handle']]['reason'] == 'collector_symbol_row_missing_or_ambiguous'
    assert records[stale['handle']]['reason'] == 'collector_row_not_qualified'
    assert records[diagnostic['handle']]['reason'] == 'collector_derived_diagnostic'
    assert records[flow['handle']]['reason'] == 'supplement_not_in_candidate_evidence_scope'

    conf = json.loads(Path(prepared['c04_config_path']).read_text(encoding='utf-8'))
    pinned_path = Path(conf['pinned_registry_path'])
    assert conf['pinned_registry_sha256'] == digest(pinned_path)
    pinned = json.loads(pinned_path.read_text(encoding='utf-8'))['evidence_registry']
    reader = EvidenceReader(pinned, run.parent, conf['decision_ms'])
    ws = C04Workspace(run, run_id=run_id, cutoff_ms=cutoff, decision_ms=conf['decision_ms'],
                      handover_sha256=conf['handover_sha256'], reader=reader, collector_v4_path=db,
                      clock_mode='live_advancing', live_output_dir=tmp_path / 'c04-live')
    artifact = ws.dispatch('artifact', {'handle_id': mixed['handle'], 'full': True})
    assert artifact['rows'][0]['last_close'] == 101.
    with pytest.raises(ValueError, match='artifact not authoritative'):
        ws.dispatch('artifact', {'handle_id': prof['handle'], 'full': True})
    with pytest.raises(ValueError, match='outside bound evidence scope'):
        ws.dispatch('artifact', {'handle_id': native['handle'], 'full': True})
    assert ws.dispatch('artifact_unqualified', {'handle_id': prof['handle'], 'full': True})['authoritative'] is False
    context = ws.dispatch('context', {'full': True})
    assert context['candidates'][0]['candidate_dossiers'][0]['collector_supplements'] == qualified['collector_supplements']
    assert context['candidates'][1]['candidate_dossiers'][1]['packet_kind'] == fallback['packet_kind']
    c04_live = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'profile', 'start_ms': base, 'end_ms': end})
    assert c04_live['eligibility'] == 'eligible_authoritative'
    assert ws.dispatch('artifact', {'handle_id': c04_live['handle'], 'full': True})['rows'][0]['records'] == 5

    # C05 reads the same real fragmented V4 WAL via the live evidence hub
    # using a deterministic decision clock and no public network connection.
    hub = SharedEvidenceHub(collector_v4_path=db)
    market = hub.refresh_v4_symbol('BTCUSDT', requests=[('profile', 900_000)], now_ms=end + 1_000)
    assert market['profile']['values']['profile_poc'] == profile_row['profile_prices_display']['poc']
    assert market['profile']['source_lineage']['proof_sha256'] == profile_row['proof_sha256']


def test_discovery_reports_effective_aligned_inputs_and_accepts_the_enriched_handle(tmp_path):
    hour = core.IV_MS['1h']
    latest = (1_797_998_400_000 // (4 * hour)) * (4 * hour)
    db = tmp_path / 'discovery-v4.sqlite3'
    collector_fixture._create_v4_db(db, now_ms=latest + 1_000_000)
    boot = (1).to_bytes(16, 'big')
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('DELETE FROM flow_rows')
        conn.execute('DELETE FROM profile_rows')
        conn.execute('DELETE FROM receipts')
        conn.execute('DELETE FROM coverage_intervals')
        for start in range(latest - 4 * hour, latest, 300_000):
            end = start + 300_000
            key = f'discovery-flow-{start}'
            conn.execute("INSERT INTO receipts VALUES (0,?,'flow',?,?,0,0,1,?,?,128,2,1,1,?,?,?,0)",
                         (boot, start, end, key, hashlib.sha256(key.encode()).digest(), end+50, end+100, end+150))
            for symbol in ('BTCUSDT', 'ETHUSDT'):
                quality = 4 if symbol == 'ETHUSDT' and start == latest - 300_000 else 1
                conn.execute("INSERT INTO flow_rows VALUES (0,?,?,?,0,0,300000,5,3,3,1,1,101000,101100,99900,100000,?,?,2000,1000,301000000,25,1,25,0,1,?,0,?,?)",
                             (boot, symbol, start, start, end-1, quality, start+10, end-5))
        first = latest - 4 * hour - 1_800_000
        for offset, duration in ((0, 3), (3, 4), (7, 3), (10, 4), (14, 1)):
            collector_fixture.TestCollectorV4Adapter._profile_fragment(conn, first + offset * 60_000,
                                                                       duration, price_scale=3)
    _, _, _, _, cfg, cutoff = _stage_c03_run(tmp_path, db, latest, lanes=('15m', '1h', '4h'), positioning=True)
    research = Research(cfg)
    try:
        baseline = research.opportunity_discovery(preview_per_group=3)
        for lane in ('15m', '1h', '4h'):
            assert baseline['enrichment_input_coverage'][lane]['flow'] == {'qualified': 1, 'partial': 1}
        assert baseline['enrichment_input_coverage']['1h']['oi'] == {'qualified': 1, 'expired': 1}
        assert baseline['enrichment_input_coverage']['1h']['profile'] == {'unavailable': 2}
        assert baseline['enrichment_input_coverage']['4h']['profile'] == {'qualified': 1, 'unavailable': 1}
        default_rows = {(row['symbol'], row['lane']): row for row in research.store.load(baseline['handle'])['rows']}
        assert 'value_interaction' in default_rows['BTCUSDT', '4h']['nominations']
        assert default_rows['BTCUSDT', '4h']['profile_evidence']['availability_ms'] < latest - 4 * hour
        assert 'profile_vah' not in default_rows['ETHUSDT', '4h']['features']
        assert research.opportunity_discovery(preview_per_group=0)['handle'] == baseline['handle']
        one_hour = research.collector_market(latest-hour, latest)['handle']
        four_hours = research.collector_market(latest-4*hour, latest)['handle']
        prof = research.collector_cards(['BTCUSDT'], 'profile', first, first+900_000)
        enriched = research.opportunity_discovery(profile_handle=prof['handle'], flow_handles=[one_hour, four_hours])
        assert enriched['handle'] != baseline['handle']
        assert set(enriched['targeted_flow_lanes']) == {'1h', '4h'}
        for lane in ('1h', '4h'):
            coverage = enriched['enrichment_input_coverage'][lane]
            assert coverage['flow'] == {'qualified': 1, 'partial': 1}
            assert coverage['profile'] == {'qualified': 1, 'unavailable': 1}
        rows = {(row['symbol'], row['lane']): row for row in research.store.load(enriched['handle'])['rows']}
        long_lane = rows['BTCUSDT', '4h']
        assert long_lane['flow_evidence']['end_ms'] == latest
        assert long_lane['flow_evidence']['start_ms'] == latest - 4 * hour
        assert long_lane['profile_evidence']['end_ms'] == latest - 4 * hour - 900_000
        assert long_lane['features']['oi_change_pct'] == pytest.approx(8.)
        assert {'value_interaction', 'flow_price_divergence', 'positioning_change'} <= set(long_lane['nominations'])
        assert 'flow_delta_fraction' not in rows['ETHUSDT', '1h']['features']
        assert 'oi_change_pct' not in rows['ETHUSDT', '1h']['features']
        assert enriched['flow_exclusions'] == {'window is incomplete or unqualified': 3}
        independence = validate_c03_independent_discovery({
            'status': 'completed', 'evidence_handles': [enriched['handle']], 'method_or_query': 'Aligned offline windows',
            'material_findings': [], 'comparative_decisions': [],
            'no_investigation_reason': 'Fixture checks the population handle without selecting a candidate.',
        }, evidence=research.evidence, store=research.store, comparative_required=False)
        assert independence['valid'], independence['errors']
        assert independence['comparative_population']['handle'] == enriched['handle']
        assert research.opportunity_discovery(profile_handle=prof['handle'], flow_handles=[four_hours, one_hour])['handle'] == enriched['handle']

        wrong = research.collector_market(latest-hour-300_000, latest-300_000)['handle']
        with pytest.raises(ValueError, match='latest closed'):
            research.opportunity_discovery(flow_handles=[wrong])
        assert cutoff == latest + 60_000
    finally:
        research.close()

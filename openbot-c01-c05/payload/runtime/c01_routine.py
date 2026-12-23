"""Owner-controlled routine C01 acquisition & deterministic core summaries (V1.1.5).
Reuses comp01_core, comp01_acquire, and c03_acquisition with shared persistent ledger.
Requires --authorize-public-network for any HTTP requests.
"""
import argparse
import json
import math
from pathlib import Path
import time

from c01_digest import build_digest
import comp01_core as core
import comp01_acquire as acquire
import c03_acquisition as acq
from c03_evidence import write_json, digest, LANES


def _record_file(file_avail, sha_map, root, path, avail_ms):
    rel = Path(path).resolve().relative_to(root).as_posix()
    file_avail[rel] = avail_ms
    sha_map[rel] = digest(Path(path))


def select_positioning_baseline(cohort,tickers,premiums,funding_info,pinned=('BTCUSDT','ETHUSDT'),budget=12):
    """Economical routine allocation, not a discovery filter. Interleave distinct lenses
    so turnover/movers cannot starve cadence-normalized funding or mark-index divergence.
    Missing/invalid cadence never receives a guessed value. Adaptive C01/C03 may extend.
    """
    import math
    scope=set(cohort)-set(pinned)
    def number(v):
        try:
            v=float(v);return v if math.isfinite(v) else None
        except (TypeError,ValueError):return None
    cadence={r['symbol']:number(r.get('fundingIntervalHours')) for r in funding_info if isinstance(r,dict) and 'symbol' in r}
    moves={r['symbol']:number(r.get('priceChangePercent')) for r in tickers if isinstance(r,dict) and r.get('symbol') in scope}
    carry={};basis={}
    for r in premiums:
        if not isinstance(r,dict) or r.get('symbol') not in scope:continue
        sym=r['symbol'];rate=number(r.get('lastFundingRate'));hours=cadence.get(sym);mark=number(r.get('markPrice'));idx=number(r.get('indexPrice'))
        if rate is not None and hours is not None and hours>0:carry[sym]=rate/hours
        if mark is not None and idx is not None and idx>0:basis[sym]=mark/idx-1
    def ranked(values,reverse=False):return sorted((s for s in values if values[s] is not None),key=lambda s:((-values[s] if reverse else values[s]),s))
    lanes=[[s for s in cohort if s in scope],ranked(moves),ranked(moves,True),ranked(carry),ranked(carry,True),ranked(basis),ranked(basis,True)]
    result=[]
    while len(result)<budget and any(lanes):
        for lane in lanes:
            while lane and lane[0] in result:lane.pop(0)
            if lane and len(result)<budget:result.append(lane.pop(0))
    return result


def run_c01_routine(
    evidence_dir,
    run_id,
    ledger_path,
    max_attempts=350,
    weight_cap=1200,
    top_n=50,
    depths=None,
    workers=4,
    prior_history_dir=None,
    prior_cutoff_ms=None,
    enable_basis=False,
    basis_max_requests=8,
    run_max_attempts=None,
    domain_caps=None,
):
    root = Path(evidence_dir).resolve()
    if root.exists() and any(root.iterdir()):
        raise ValueError('use empty evidence_dir for fresh C01 live acquisition')
    for sub in ('raw', 'klines', 'spot', 'positioning', 'analysis', 'basis', 'external'):
        (root / sub).mkdir(parents=True, exist_ok=True)
    depths = depths or {'4h': 210, '1h': 240, '15m': 288}
    file_avail = {}
    sha_map = {}
    acq_start_ms = int(time.time() * 1000)

    client = acq.public_client(
        max_attempts=max_attempts,
        weight_cap=weight_cap,
        ledger_path=ledger_path,
        run_id=run_id,
        run_max_attempts=run_max_attempts or max_attempts,
        domain_caps=domain_caps,
    )
    try:
        # 1. Universe snapshots with distinct UTC watermarks
        snaps = acquire.fetch_binance_snapshots(client, root / 'raw')
        cutoff_ms = snaps['cutoff_ms']
        snap_avail_ms = int(time.time() * 1000)
        for tag in ('server_time', 'exchange_info', 'ticker24h', 'premium_all', 'funding_info'):
            _record_file(file_avail, sha_map, root, root / 'raw' / f'{tag}.json', snap_avail_ms)

        universe = acquire.parse_exchange_universe(snaps['exchange_info'], include_index=True)
        write_json(root / 'raw' / 'universe_parsed.json', universe)
        _record_file(file_avail, sha_map, root, root / 'raw' / 'universe_parsed.json', snap_avail_ms)

        prem_sum = core.premium_universe_summary(snaps['premium_all'], universe['eligible'], snaps['funding_info'])
        write_json(root / 'raw' / 'premium_summary_raw.json', prem_sum)
        _record_file(file_avail, sha_map, root, root / 'raw' / 'premium_summary_raw.json', snap_avail_ms)

        # 2. Dynamic turnover cohorts (all eligible + COIN-only)
        coh_all = acquire.select_dynamic_cohort(snaps['ticker24h'], universe['eligible'], top_n=top_n, pinned=('BTCUSDT', 'ETHUSDT'))
        coh_coin = acquire.select_dynamic_cohort(snaps['ticker24h'], universe['coin_symbols'], top_n=top_n, pinned=('BTCUSDT', 'ETHUSDT'))
        write_json(root / 'raw' / 'cohort_top50.json', coh_all)
        write_json(root / 'raw' / 'cohort_coin_top50.json', coh_coin)
        _record_file(file_avail, sha_map, root, root / 'raw' / 'cohort_top50.json', snap_avail_ms)
        _record_file(file_avail, sha_map, root, root / 'raw' / 'cohort_coin_top50.json', snap_avail_ms)

        cohort = coh_all['cohort']
        onboard = {
            s: {
                'onboardDate': universe['metadata'][s]['onboardDate'],
                'onboard_utc': core.ms_iso(universe['metadata'][s]['onboardDate']) if universe['metadata'][s].get('onboardDate') else None,
                'underlyingType': universe['metadata'][s]['underlyingType'],
                'underlyingSubType': universe['metadata'][s]['underlyingSubType'],
            }
            for s in cohort
        }
        write_json(root / 'raw' / 'cohort_onboard_report.json', onboard)
        _record_file(file_avail, sha_map, root, root / 'raw' / 'cohort_onboard_report.json', snap_avail_ms)

        # 3. Closed kline histories (4h, 1h, 15m) for dynamic cohort
        krep = acq.acquire_histories(
            client, cohort, list(LANES), cutoff_ms, root / 'klines',
            prior_history_dir=prior_history_dir, prior_cutoff_ms=prior_cutoff_ms,
            depths=depths, workers=workers,
        )
        klines_avail_ms = int(time.time() * 1000)
        krep_json = {
            'cutoff_ms': cutoff_ms,
            'status': krep['status'],
            'depths_requested': depths,
            'errors': krep['errors'],
            'unpublished': krep['unpublished'],
            'stopped': krep['stopped'],
            'attempts': krep['attempts'],
            'results': {f'{s}:{l}': r for (s, l), r in krep['results'].items() if r},
        }
        write_json(root / 'klines' / 'acquisition_report.json', krep_json)
        _record_file(file_avail, sha_map, root, root / 'klines' / 'acquisition_report.json', klines_avail_ms)
        for s in cohort:
            for l in LANES:
                p = root / 'klines' / f'klines_{s}_{l}.csv'
                if p.is_file():
                    _record_file(file_avail, sha_map, root, p, klines_avail_ms)

        # 4. Spot baseline (BTCUSDT, ETHUSDT)
        spot_syms = [s for s in ('BTCUSDT', 'ETHUSDT') if s in universe['eligible']]
        spot_time = client.get('/api/v3/time', {}, tag='spot_time')
        snaps['watermarks_utc']['spot_ticker24h'] = acquire.utc_now_iso()
        spot_tickers = {}
        for s in spot_syms:
            st_raw = client.get('/api/v3/ticker/24hr', {'symbol': s}, tag=f'spot_ticker24h_{s}')
            spot_tickers[s] = st_raw
            sp_path = root / 'spot' / f'spot_ticker24h_{s}.json'
            write_json(sp_path, st_raw)
            _record_file(file_avail, sha_map, root, sp_path, int(time.time() * 1000))
        srep = acq.acquire_spot_histories(client, spot_syms, list(LANES), cutoff_ms, root / 'spot', depths=depths, workers=2)
        spot_avail_ms = int(time.time() * 1000)
        for s in spot_syms:
            for l in LANES:
                p = root / 'spot' / f'spot_klines_{s}_{l}.csv'
                if p.is_file():
                    _record_file(file_avail, sha_map, root, p, spot_avail_ms)
        spot_sum = {
            'spot_server_time': spot_time,
            'cutoff_ms': cutoff_ms,
            'symbols': spot_syms,
            'tickers': {s: {'lastPrice': t.get('lastPrice'), 'priceChangePercent': t.get('priceChangePercent'), 'quoteVolume': t.get('quoteVolume')} for s, t in spot_tickers.items()},
            'klines_status': srep['status'],
            'errors': srep['errors'],
            'unpublished': srep['unpublished'],
        }
        write_json(root / 'spot' / 'spot_summary.json', spot_sum)
        _record_file(file_avail, sha_map, root, root / 'spot' / 'spot_summary.json', spot_avail_ms)

        # 5. Positioning baseline (BTC/ETH full + notable cohort symbols OI/funding/oi_live)
        extra_pos = select_positioning_baseline(cohort, snaps['ticker24h'], snaps['premium_all'], snaps['funding_info'], pinned=spot_syms)

        oi_summary = {}
        funding_summary_out = {}
        ratios_latest = {}
        pos_errors = []

        def _fetch_pos(sym, kind, period=None, limit=48):
            try:
                rec = acq.positioning(client, sym, kind, cutoff_ms, limit=limit, period=period)
                fname = {'oi': 'oihist', 'funding': 'funding', 'global_account_ls': 'global_account_ls',
                         'top_pos_ls': 'top_pos_ls', 'taker_ls': 'taker_ls', 'oi_live': 'oi_live'}[kind]
                p = root / 'positioning' / (f'{fname}_{sym}' + (f'_{period}' if period else '') + '.json')
                payload = rec['rows'][0] if kind == 'oi_live' else rec['rows']
                write_json(p, payload)
                _record_file(file_avail, sha_map, root, p, rec['retrieved_ms'])
                return rec['rows']
            except Exception as exc:
                pos_errors.append({'symbol': sym, 'kind': kind, 'period': period, 'error': str(exc)[:200]})
                return None

        for s in spot_syms + extra_pos:
            for per in ('1h', '4h'):
                rows = _fetch_pos(s, 'oi', per, limit=48)
                if rows:
                    oi_summary.setdefault(s, {})[per] = core.oi_changes(rows, {'last_1': 1, 'last_4': 4, 'last_12': 12}, expected_interval_ms=core.IV_MS[per])
            frows = _fetch_pos(s, 'funding', None, limit=30)
            if frows:
                funding_summary_out[s] = core.funding_summary(frows, last_n=9)
            lrows = _fetch_pos(s, 'oi_live', None, limit=1)
            if lrows:
                ratios_latest.setdefault(s, {})['oi_live'] = lrows[0]
            if s in spot_syms:
                for kind in ('global_account_ls', 'top_pos_ls', 'taker_ls'):
                    for per in ('1h', '4h'):
                        rrows = _fetch_pos(s, kind, per, limit=24)
                        if rrows:
                            ratios_latest.setdefault(s, {})[f'{kind}:{per}'] = rrows[-1]

        pos_avail_ms = int(time.time() * 1000)
        write_json(root / 'positioning' / 'oi_summary.json', oi_summary)
        write_json(root / 'positioning' / 'funding_history_summary.json', funding_summary_out)
        write_json(root / 'positioning' / 'ratios_latest.json', {'ratios': ratios_latest, 'errors': pos_errors})
        for fn in ('oi_summary.json', 'funding_history_summary.json', 'ratios_latest.json'):
            _record_file(file_avail, sha_map, root, root / 'positioning' / fn, pos_avail_ms)

        # 6. Deterministic C01 core analytical summaries
        loaded = {}
        for l in LANES:
            loaded[l] = {}
            for s in cohort:
                p = root / 'klines' / f'klines_{s}_{l}.csv'
                if p.is_file():
                    loaded[l][s] = core.load_klines_csv(str(p))

        cov = core.coverage_report([{'symbol': s, 'interval': l, 'path': str(root / 'klines' / f'klines_{s}_{l}.csv')} for s in cohort for l in LANES], cutoff_ms=cutoff_ms)
        rwa_syms = [s for s in universe['eligible'] if 'RWA' in universe['metadata'][s].get('underlyingSubType', [])]
        tick_map = {r['symbol']: r for r in snaps['ticker24h'] if isinstance(r, dict) and 'symbol' in r}
        movers = []
        for s in cohort:
            raw_pct = (tick_map.get(s) or {}).get('priceChangePercent')
            try:
                pct_val = float(raw_pct)
            except (TypeError, ValueError):
                continue
            if math.isfinite(pct_val):
                movers.append([s, pct_val])
        movers.sort(key=lambda x: (x[1], x[0]))
        universe_analysis = {
            'cutoff_ms': cutoff_ms,
            'cutoff_utc': core.ms_iso_full(cutoff_ms),
            'eligible_count': len(universe['eligible']),
            'coin_count': len(universe['coin_symbols']),
            'non_coin_symbols': universe['non_coin_symbols'],
            'rwa_symbols': rwa_syms,
            'cohort_count': len(cohort),
            'coverage_summary': {k: cov[k] for k in ('n_missing', 'n_ok', 'n_fresh', 'n_with_forming')},
            'premium_summary': prem_sum,
            'cohort_top10_movers_up': movers[-10:][::-1],
            'cohort_top10_movers_down': movers[:10],
        }
        write_json(root / 'analysis' / 'universe_analysis.json', universe_analysis)

        primary = {}
        for s in spot_syms:
            primary[s] = {}
            for l in LANES:
                rows = loaded[l].get(s, [])
                if not rows:
                    primary[s][l] = {'status': 'unavailable'}
                    continue
                step = {'4h': 6, '1h': 8, '15m': 16}[l]
                primary[s][l] = {
                    'bars': len(rows),
                    'last_close': rows[-1]['c'],
                    'last_close_ms': rows[-1]['ct'],
                    'ret_6': core.returns_at(rows, 6, cutoff_ms=cutoff_ms),
                    'ret_16': core.returns_at(rows, 16, cutoff_ms=cutoff_ms),
                    'ret_32': core.returns_at(rows, 32, cutoff_ms=cutoff_ms),
                    'eff_16': core.efficiency_at(rows, 16, cutoff_ms=cutoff_ms),
                    'blocks': core.block_table(rows, step=step, count=4, cutoff_ms=cutoff_ms, with_effort=True),
                    'range_32': core.range_at(rows, 32, cutoff_ms=cutoff_ms),
                    'range_pctile_32_past_only': core.rolling_range_percentile(rows, 32, cutoff_ms=cutoff_ms, past_only=True, tie_mode='midrank'),
                    'atr_14': core.atr_pct(rows, 14, cutoff_ms=cutoff_ms),
                    'vwap_32_qb': core.vwap(rows, method='quote_base', cutoff_ms=cutoff_ms, last_n=32),
                    'vol_split_24': core.vol_split(rows, 24, cutoff_ms=cutoff_ms),
                    'swings_k3': core.swings(rows, k=3, cutoff_ms=cutoff_ms, take=6),
                }
        if 'BTCUSDT' in loaded['1h'] and 'ETHUSDT' in loaded['1h']:
            primary['eth_vs_btc_1h_48'] = core.pearson_corr_beta(loaded['1h']['ETHUSDT'][-49:], loaded['1h']['BTCUSDT'][-49:])
        if 'BTCUSDT' in loaded['4h'] and 'ETHUSDT' in loaded['4h']:
            primary['eth_vs_btc_4h_48'] = core.pearson_corr_beta(loaded['4h']['ETHUSDT'][-49:], loaded['4h']['BTCUSDT'][-49:])
        write_json(root / 'analysis' / 'primary_btc_eth.json', primary)

        broad = {}
        for l, win, offs in (('4h', 16, (4, 0)), ('1h', 24, (6, 0)), ('15m', 32, (8, 0))):
            metrics = {
                'atr14_pct': lambda sub: core.atr_pct(sub, 14).get('atr_pct'),
                'eff': lambda sub: core.efficiency_at(sub, win).get('efficiency'),
                'tb_base_pct': lambda sub: core._taker_shares(sub[1:])[0],
                'tb_quote_pct': lambda sub: core._taker_shares(sub[1:])[1],
                'beta_btc': lambda sub, bsub: core.pearson_corr_beta(sub, bsub).get('beta') if bsub else None,
                'corr_btc': lambda sub, bsub: core.pearson_corr_beta(sub, bsub).get('corr') if bsub else None,
            }
            bs = core.broad_summary(loaded[l], window=win, offsets=offs, benchmark='BTCUSDT', cutoff_ms=cutoff_ms, interval=l, metrics=metrics)
            tr = core.population_transitions(bs, offs[0], offs[1])
            broad[l] = {'summary': bs, 'transitions': tr}
        write_json(root / 'analysis' / 'broad_cohort_analysis.json', broad)

        write_json(root / 'analysis' / 'c01_digest.json', build_digest(universe_analysis, primary, broad, spot_sum, oi_summary, funding_summary_out, snaps['watermarks_utc']))
        anal_avail_ms = int(time.time() * 1000)
        for fn in ('universe_analysis.json', 'primary_btc_eth.json', 'broad_cohort_analysis.json', 'c01_digest.json'):
            _record_file(file_avail, sha_map, root, root / 'analysis' / fn, anal_avail_ms)

        # 7. Basis MCP permanently retired from active runtime dependencies
        basis_summary = {'enabled': False, 'status': 'retired', 'reason': 'basis_permanently_excluded', 'probe_executed': False}
        if False and enable_basis:
            from basis_accounted import AccountedBasis
            bclient = AccountedBasis(client.ledger,max_requests=basis_max_requests)
            basis_summary = {'enabled': True, 'status': 'ok', 'calls': []}
            try:
                tools = bclient.connect()
                for tf in ('4h', '1h', '15m'):
                    if bclient.stopped or bclient.attempts >= basis_max_requests:
                        break
                    try:
                        res = core.basis_breadth(bclient, tf, universe_size=100, lookback=300, limit=30)
                        bpath = root / 'basis' / f'breadth_u100_{tf}.json'
                        write_json(bpath, res)
                        _record_file(file_avail, sha_map, root, bpath, int(time.time() * 1000))
                        basis_summary['calls'].append({'tool': 'screener_run', 'tf': tf, 'status': res.get('status')})
                    except Exception as exc:
                        basis_summary['calls'].append({'tool': 'screener_run', 'tf': tf, 'status': 'error', 'error': str(exc)[:200]})
                if not bclient.stopped and 'market_dominance' in tools and bclient.attempts < basis_max_requests:
                    try:
                        dom = bclient.call('market_dominance', {})
                        dpath = root / 'basis' / 'market_dominance.json'
                        write_json(dpath, dom)
                        _record_file(file_avail, sha_map, root, dpath, int(time.time() * 1000))
                        basis_summary['calls'].append({'tool': 'market_dominance', 'status': 'ok'})
                    except Exception as exc:
                        basis_summary['calls'].append({'tool': 'market_dominance', 'status': 'error', 'error': str(exc)[:200]})
            except Exception as exc:
                basis_summary['status'] = 'degraded'
                basis_summary['error'] = str(exc)[:200]
            if basis_summary['status']=='ok' and (not basis_summary['calls'] or any(x['status']!='ok' for x in basis_summary['calls'])):basis_summary['status']='degraded'
            bspath = root / 'basis' / 'basis_summary.json'
            write_json(bspath, basis_summary)
            _record_file(file_avail, sha_map, root, bspath, int(time.time() * 1000))

        # 8. Snapshot summary and acquisition report
        snap_sum = {
            'run_id': run_id,
            'cutoff_ms': cutoff_ms,
            'cutoff_utc': core.ms_iso_full(cutoff_ms),
            'watermarks_utc': snaps['watermarks_utc'],
            'eligible_count': len(universe['eligible']),
            'cohort_count': len(cohort),
        }
        write_json(root / 'raw' / 'snapshot_summary.json', snap_sum)
        _record_file(file_avail, sha_map, root, root / 'raw' / 'snapshot_summary.json', snap_avail_ms)

        acq_end_ms = int(time.time() * 1000)
        report = {
            'schema': 'c01-acquisition-report-v1',
            'run_id': run_id,
            'cutoff_ms': cutoff_ms,
            'cutoff_utc': core.ms_iso_full(cutoff_ms),
            'acquisition_start_ms': acq_start_ms,
            'acquisition_end_ms': acq_end_ms,
            'eligible_count': len(universe['eligible']),
            'cohort_count': len(cohort),
            'klines_status': krep['status'],
            'spot_status': srep['status'],
            'positioning_errors': pos_errors,
            'basis_summary': basis_summary,
            'file_available_ms': file_avail,
            'file_sha256': sha_map,
            'ledger_summary': client.ledger.summary() if client.ledger else None,
        }
        rep_path = root / 'acquisition_report.json'
        write_json(rep_path, report)
        return report
    finally:
        client.transport.close()


def main():
    p = argparse.ArgumentParser(description='Owner-controlled C01 routine live acquisition')
    p.add_argument('--evidence-dir', required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--ledger', required=True)
    p.add_argument('--max-attempts', type=int, default=350)
    p.add_argument('--weight-cap', type=int, default=1200)
    p.add_argument('--top-n', type=int, default=50)
    p.add_argument('--workers', type=int, default=4)
    p.add_argument('--depths', default='{"4h":210,"1h":240,"15m":288}')
    p.add_argument('--enable-basis', action='store_true')
    p.add_argument('--basis-max-requests', type=int, default=8)
    p.add_argument('--authorize-public-network', action='store_true', required=True)
    a = p.parse_args()
    if not a.authorize_public_network:
        raise ValueError('owner authorization required')
    rep = run_c01_routine(
        a.evidence_dir, a.run_id, a.ledger,
        max_attempts=a.max_attempts, weight_cap=a.weight_cap, top_n=a.top_n,
        depths=json.loads(a.depths), workers=a.workers,
        enable_basis=a.enable_basis, basis_max_requests=a.basis_max_requests,
    )
    print(json.dumps({
        'run_id': rep['run_id'],
        'cutoff_ms': rep['cutoff_ms'],
        'cutoff_utc': rep['cutoff_utc'],
        'eligible_count': rep['eligible_count'],
        'cohort_count': rep['cohort_count'],
        'klines_status': rep['klines_status'],
        'spot_status': rep['spot_status'],
        'files_recorded': len(rep['file_sha256']),
        'ledger_summary': rep['ledger_summary'],
    }, indent=2))


if __name__ == '__main__':
    main()

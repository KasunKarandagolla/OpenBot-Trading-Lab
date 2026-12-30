"""V2.0 scope-aware C01 routine acquisition backed by persistent `market_cache_v2.sqlite`.

Supports:
- Full eligible COIN universe (~517) visibility in complete/partial/auto scopes
- Strictly scoped target symbols + benchmarks in targeted scope (never asserts whole-market stability)
- Hybrid incremental 15M->1H/4H splice via per-series watermarks + independent benchmark 1D refresh
- Separate COIN, COIN_RWA (incl. gold-tagged), and INDEX disclosures
- Exact analytical slice lengths preserved on exported CSV mirror for seamless C03 tool compatibility
- Economical deterministic Preflight Attention Report (`preflight_attention.json`)
"""
from datetime import datetime, timezone
import json
import math
import time
from pathlib import Path

from c01_digest import build_digest
import c01_routine
import comp01_acquire as acquire
import comp01_core as core
import c03_acquisition as acq
from c03_evidence import digest, write_json, LANES
import market_cache as mc
import preflight as pf

DAY_MS = 86_400_000


def derive_closed_weekly_context(rows_1d, cutoff_ms):
    """Derive closed UTC weekly OHLC levels ONLY from contiguous aligned closed daily bars.

    Preserves cutoff_ms and explicitly separates completed Mon..Sun UTC weeks from any
    incomplete week in progress (never labeling a partial week as a closed weekly bar).
    """
    closed = core.closed_bars(rows_1d or [], cutoff_ms)
    if not closed:
        return {'status': 'unavailable', 'reason': 'no_closed_daily_bars', 'cutoff_ms': cutoff_ms}
    by_week = {}
    for r in closed:
        dt = datetime.fromtimestamp(r['t'] / 1000.0, tz=timezone.utc)
        if dt.hour != 0 or dt.minute != 0 or dt.second != 0 or r['ct'] != r['t'] + DAY_MS - 1:
            continue
        wk_open_ms = r['t'] - dt.weekday() * DAY_MS
        by_week.setdefault(wk_open_ms, []).append(r)
    if not by_week:
        return {'status': 'unavailable', 'reason': 'no_utc_day_aligned_bars', 'cutoff_ms': cutoff_ms}
    closed_weeks = []
    current_week = None
    latest_wk_open = max(by_week)
    for wk_open in sorted(by_week):
        days = sorted(by_week[wk_open], key=lambda x: x['t'])
        expected_ts = [wk_open + i * DAY_MS for i in range(7)]
        contiguous_7 = (len(days) == 7 and [d['t'] for d in days] == expected_ts and days[-1]['ct'] <= cutoff_ms)
        if contiguous_7:
            closed_weeks.append({
                'week_open_ms': wk_open,
                'week_open_utc': core.ms_iso_full(wk_open),
                'week_close_ms': days[-1]['ct'],
                'week_close_utc': core.ms_iso_full(days[-1]['ct']),
                'days_present': 7,
                'complete': True,
                'o': days[0]['o'],
                'h': max(d['h'] for d in days),
                'l': min(d['l'] for d in days),
                'c': days[-1]['c'],
                'qv': sum(d['qv'] for d in days),
            })
        elif wk_open == latest_wk_open:
            # Verify contiguous from Monday through latest closed day
            exp_partial = [wk_open + i * DAY_MS for i in range(len(days))]
            is_contig = ([d['t'] for d in days] == exp_partial)
            current_week = {
                'week_open_ms': wk_open,
                'week_open_utc': core.ms_iso_full(wk_open),
                'last_closed_day_ms': days[-1]['ct'],
                'last_closed_day_utc': core.ms_iso_full(days[-1]['ct']),
                'closed_days_so_far': len(days),
                'contiguous_from_monday': is_contig,
                'complete': False,
                'status': 'incomplete_week_in_progress',
                'o': days[0]['o'] if is_contig else None,
                'h_so_far': max(d['h'] for d in days),
                'l_so_far': min(d['l'] for d in days),
                'last_closed_day_close': days[-1]['c'],
            }
    return {
        'status': 'ok' if closed_weeks else 'insufficient_closed_week',
        'cutoff_ms': cutoff_ms,
        'closed_weeks_count': len(closed_weeks),
        'prior_closed_weeks': closed_weeks[-4:],
        'latest_closed_week': closed_weeks[-1] if closed_weeks else None,
        'current_week_progress': current_week,
        'note': 'Derived strictly from aligned closed UTC 1D bars (Mon 00:00Z..Sun 23:59:59.999Z). Incomplete current week is explicitly separated.',
    }


def build_benchmark_1d_summary(rows_1d, cutoff_ms):
    closed = core.closed_bars(rows_1d or [], cutoff_ms)
    if not closed:
        return {'status': 'unavailable', 'reason': 'no_closed_daily_bars'}
    return {
        'status': 'ok',
        'bars': len(closed),
        'last_close': closed[-1]['c'],
        'last_close_ms': closed[-1]['ct'],
        'last_close_utc': core.ms_iso_full(closed[-1]['ct']),
        'ret_7': core.returns_at(closed, 7, cutoff_ms=cutoff_ms),
        'ret_14': core.returns_at(closed, 14, cutoff_ms=cutoff_ms),
        'ret_30': core.returns_at(closed, 30, cutoff_ms=cutoff_ms),
        'range_30': core.range_at(closed, 30, cutoff_ms=cutoff_ms),
        'range_60': core.range_at(closed, 60, cutoff_ms=cutoff_ms),
        'atr_14': core.atr_pct(closed, 14, cutoff_ms=cutoff_ms),
        'vwap_30_qb': core.vwap(closed, method='quote_base', cutoff_ms=cutoff_ms, last_n=30),
        'swings_k3': core.swings(closed, k=3, cutoff_ms=cutoff_ms, take=6),
        'weekly_derived': derive_closed_weekly_context(closed, cutoff_ms),
    }


def _record(file_avail, sha_map, root, path, avail_ms):
    rel = Path(path).resolve().relative_to(root).as_posix()
    file_avail[rel] = avail_ms
    sha_map[rel] = digest(Path(path))


def run_c01_routine_v2(
    evidence_dir,
    run_id,
    ledger_path,
    cache_path,
    *,
    prior_state=None,
    prior_preflight=None,
    request_text='Perform fresh market research.',
    explicit_scope=None,
    target_symbols=None,
    max_attempts=800,
    cold_max_attempts=2500,
    weight_cap=1200,
    top_n=50,
    workers=4,
    retention_depths=None,
    analytical_depths=None,
    run_max_attempts=None,
    domain_caps=None,
    benchmarks=('BTCUSDT', 'ETHUSDT'),
    external_news_check=None,
):
    root = Path(evidence_dir).resolve()
    if root.exists() and any(root.iterdir()):
        raise ValueError('use empty evidence_dir for fresh C01 v2 acquisition')
    for sub in ('raw', 'klines', 'spot', 'positioning', 'analysis', 'basis', 'external'):
        (root / sub).mkdir(parents=True, exist_ok=True)

    ret_depths = retention_depths or dict(mc.DEFAULT_RETENTION)
    ana_depths = analytical_depths or dict(mc.DEFAULT_ANALYTICAL_DEPTHS)
    intraday_ana = {l: ana_depths[l] for l in LANES}

    acq_start_ms = int(time.time() * 1000)
    file_avail, sha_map = {}, {}
    import diagnostic_spans as _ds
    c01_spans = _ds.SpanRecorder(root / 'raw' / 'c01_task_spans.jsonl', run_id=run_id, component='c01')

    # 1. Request routing BEFORE heavy acquisition so targeted stays strictly targeted!
    routing = pf.route_request_scope(
        request_text, state=prior_state, explicit_scope=explicit_scope,
        target_symbols=target_symbols, now_ms=acq_start_ms,
    )
    sync_scope = routing['sync_scope']

    cache = mc.MarketCache(cache_path)
    is_cold = not cache.get_all_meta('15m')
    eff_max_attempts = cold_max_attempts if (is_cold and sync_scope == 'broad') else max_attempts
    eff_run_max = max(eff_max_attempts, run_max_attempts or eff_max_attempts)

    client = acq.public_client(
        max_attempts=eff_max_attempts,
        weight_cap=weight_cap,
        ledger_path=ledger_path,
        run_id=run_id,
        run_max_attempts=eff_run_max,
        domain_caps=domain_caps,
    )
    try:
        # 2. Lightweight exchange snapshots (dynamic universe taxonomy + watermarks)
        with c01_spans.span('binance_snapshots', stage='native_acquisition'):
            snaps = acquire.fetch_binance_snapshots(client, root / 'raw')
        cutoff_ms = snaps['cutoff_ms']
        # Bind the successful native snapshot to the shared cache consumed by
        # C04 positioning and C05 recovery. Omitted symbols stay unknown.
        funding_rows = snaps.get('funding_info')
        funding_info = mc.core.funding_info_snapshot(funding_rows)
        snapshot_times = {
            tag: int(datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp() * 1000)
            for tag, timestamp in snaps['watermarks_utc'].items()
        }
        if funding_info is not None:
            try:
                mc.write_cached_json(
                    Path(cache_path).resolve().parent / 'funding_info_cache.json',
                    {'funding_info': funding_info}, fetched_ms=snapshot_times['funding_info'], ttl_s=3600,
                    source='binance_fapi_fundingInfo', cache_key='funding_info',
                )
            except OSError:
                # The retained raw snapshot remains authoritative for this run.
                pass
        for tag in ('server_time', 'exchange_info', 'ticker24h', 'premium_all', 'funding_info'):
            _record(file_avail, sha_map, root, root / 'raw' / f'{tag}.json', snapshot_times[tag])

        taxonomy = mc.parse_universe_taxonomy(snaps['exchange_info'], snaps['ticker24h'], top_n=top_n, pinned=benchmarks)
        # Keep backward-compatible universe_parsed.json and cohort_top50.json shapes for c03_retained
        universe_compat = {
            'eligible': taxonomy['eligible_all'],
            'coin_symbols': taxonomy['eligible_coin'],
            'non_coin_symbols': taxonomy['index_symbols'],
            'coin_pure': taxonomy['coin_pure'],
            'coin_rwa': taxonomy['coin_rwa'],
            'coin_rwa_gold': taxonomy['coin_rwa_gold'],
            'delisted_symbols': taxonomy['delisted_symbols'],
            'universe_hash': taxonomy['universe_hash'],
            'metadata': taxonomy['metadata'],
        }
        write_json(root / 'raw' / 'universe_parsed.json', universe_compat)
        write_json(root / 'raw' / 'universe_taxonomy_v2.json', taxonomy)
        _record(file_avail, sha_map, root, root / 'raw' / 'universe_parsed.json', int(time.time() * 1000))
        _record(file_avail, sha_map, root, root / 'raw' / 'universe_taxonomy_v2.json', int(time.time() * 1000))

        # Cohort tag preserved strictly as metadata / liquidity reference
        if sync_scope == 'targeted':
            active_syms = list(dict.fromkeys([*(b for b in benchmarks if b in taxonomy['eligible_all']), *(s for s in (target_symbols or []) if s in taxonomy['eligible_all'])]))
            if not active_syms:
                raise ValueError('targeted request matched no eligible trading symbols')
        else:
            active_syms = taxonomy['eligible_coin']

        coh_compat = {
            'status': 'ok',
            'cohort': taxonomy['top50_cohort'],
            'n_cohort': len(taxonomy['top50_cohort']),
            'sync_scope': sync_scope,
            'active_symbols_count': len(active_syms),
            'note': 'top_50 is a liquidity metadata tag only, never an acquisition boundary for broad sync.',
        }
        write_json(root / 'raw' / 'cohort_top50.json', coh_compat)
        _record(file_avail, sha_map, root, root / 'raw' / 'cohort_top50.json', int(time.time() * 1000))

        prem_sum = core.premium_universe_summary(snaps['premium_all'], taxonomy['eligible_coin'], snaps['funding_info'])
        write_json(root / 'raw' / 'premium_summary_raw.json', prem_sum)
        _record(file_avail, sha_map, root, root / 'raw' / 'premium_summary_raw.json', int(time.time() * 1000))

        # 3. Hybrid incremental cache sync (per-series watermarks + 15M->1H/4H splice + benchmark 1D)
        sync_mode = 'targeted' if sync_scope == 'targeted' else ('cold' if is_cold else 'auto')
        with c01_spans.span('market_cache_sync', stage='native_acquisition', meta={'mode': sync_mode, 'symbol_count': len(active_syms)}):
            sync_rep = mc.sync_cache_with_client(
                cache, client, taxonomy, cutoff_ms,
                symbols=active_syms,
                include_1d_benchmarks=tuple(b for b in benchmarks if b in taxonomy['eligible_all']),
                depths=ret_depths,
                workers=workers,
                mode=sync_mode,
            )
        write_json(root / 'raw' / 'cache_sync_report.json', sync_rep)
        _record(file_avail, sha_map, root, root / 'raw' / 'cache_sync_report.json', int(time.time() * 1000))

        # 4. Economical deterministic Preflight Attention Report
        preflight_rep = pf.compute_preflight_attention(
            cache=cache,
            cutoff_ms=cutoff_ms,
            sync_scope=sync_scope,
            universe_taxonomy=taxonomy if sync_scope == 'broad' else None,
            state=prior_state,
            prior_preflight=prior_preflight,
            target_symbols=target_symbols,
            external_news_check=external_news_check,
            now_ms=int(time.time() * 1000),
            analytical_depth_4h=ana_depths['4h'],
        )
        preflight_rep['routing'] = routing
        write_json(root / 'analysis' / 'preflight_attention.json', preflight_rep)
        _record(file_avail, sha_map, root, root / 'analysis' / 'preflight_attention.json', int(time.time() * 1000))

        # 5. Export closed-bar analytical-depth CSV mirror + freeze row sources & contract_meta at start time
        kline_row_sources = {}
        mirror_rep = cache.export_csv_mirror(active_syms, LANES, cutoff_ms, root / 'klines', analytical_depths=intraday_ana, sources_out=kline_row_sources)
        klines_avail_ms = int(time.time() * 1000)
        for s in active_syms:
            for l in LANES:
                p = root / 'klines' / f'klines_{s}_{l}.csv'
                if p.is_file():
                    _record(file_avail, sha_map, root, p, klines_avail_ms)
        # Also export benchmark 1D CSVs for strategic charts & verification
        bench_1d_dir = root / 'klines_1d'
        bench_1d_present = [b for b in benchmarks if b in taxonomy['eligible_all']]
        if bench_1d_present:
            cache.export_csv_mirror(bench_1d_present, ('1d',), cutoff_ms, bench_1d_dir, analytical_depths={'1d': ana_depths['1d']}, sources_out=kline_row_sources)
            for b in bench_1d_present:
                p1d = bench_1d_dir / f'klines_{b}_1d.csv'
                if p1d.is_file():
                    _record(file_avail, sha_map, root, p1d, klines_avail_ms)
        write_json(root / 'raw' / 'kline_row_sources.json', {
            'schema': 'openbot-kline-row-sources-v1',
            'default_source': 'native',
            'non_default_sources': kline_row_sources,
        })
        _record(file_avail, sha_map, root, root / 'raw' / 'kline_row_sources.json', klines_avail_ms)
        all_cm = cache.get_contract_meta()
        frozen_cm = {s: all_cm[s] for s in active_syms if s in all_cm}
        write_json(root / 'raw' / 'frozen_contract_meta.json', frozen_cm)
        _record(file_avail, sha_map, root, root / 'raw' / 'frozen_contract_meta.json', klines_avail_ms)

        # 6. Spot baseline (BTCUSDT, ETHUSDT)
        spot_syms = [s for s in benchmarks if s in taxonomy['eligible_all']]
        spot_tickers = {}
        spot_time = client.get('/api/v3/time', {}, tag='spot_time')
        for s in spot_syms:
            st_raw = client.get('/api/v3/ticker/24hr', {'symbol': s}, tag=f'spot_ticker24h_{s}')
            spot_tickers[s] = st_raw
            sp_path = root / 'spot' / f'spot_ticker24h_{s}.json'
            write_json(sp_path, st_raw)
            _record(file_avail, sha_map, root, sp_path, int(time.time() * 1000))
        srep = acq.acquire_spot_histories(client, spot_syms, list(LANES), cutoff_ms, root / 'spot', depths=intraday_ana, workers=2)
        spot_avail_ms = int(time.time() * 1000)
        for s in spot_syms:
            for l in LANES:
                p = root / 'spot' / f'spot_klines_{s}_{l}.csv'
                if p.is_file():
                    _record(file_avail, sha_map, root, p, spot_avail_ms)
        spot_sum = {
            'spot_server_time': spot_time, 'cutoff_ms': cutoff_ms, 'symbols': spot_syms,
            'tickers': {s: {'lastPrice': t.get('lastPrice'), 'priceChangePercent': t.get('priceChangePercent'), 'quoteVolume': t.get('quoteVolume')} for s, t in spot_tickers.items()},
            'klines_status': srep['status'], 'errors': srep['errors'], 'unpublished': srep['unpublished'],
        }
        write_json(root / 'spot' / 'spot_summary.json', spot_sum)
        _record(file_avail, sha_map, root, root / 'spot' / 'spot_summary.json', spot_avail_ms)

        # 7. Positioning baseline (benchmarks full + notable movers in broad sync)
        extra_pos = [] if sync_scope == 'targeted' else c01_routine.select_positioning_baseline(
            taxonomy['top50_cohort'], snaps['ticker24h'], snaps['premium_all'], snaps['funding_info'], pinned=spot_syms
        )
        oi_summary, funding_summary_out, ratios_latest, pos_errors = {}, {}, {}, []

        def _fetch_pos(sym, kind, period=None, limit=48):
            try:
                rec = acq.positioning(client, sym, kind, cutoff_ms, limit=limit, period=period)
                fname = {'oi': 'oihist', 'funding': 'funding', 'global_account_ls': 'global_account_ls',
                         'top_pos_ls': 'top_pos_ls', 'taker_ls': 'taker_ls', 'oi_live': 'oi_live'}[kind]
                p = root / 'positioning' / (f'{fname}_{sym}' + (f'_{period}' if period else '') + '.json')
                payload = rec['rows'][0] if kind == 'oi_live' else rec['rows']
                write_json(p, payload)
                _record(file_avail, sha_map, root, p, rec['retrieved_ms'])
                return rec['rows']
            except Exception as exc:
                pos_errors.append({'symbol': sym, 'kind': kind, 'period': period, 'error': str(exc)[:200]})
                return None

        pos_targets = list(dict.fromkeys(spot_syms + (target_symbols or [] if sync_scope == 'targeted' else extra_pos)))
        for s in pos_targets:
            if s not in taxonomy['eligible_all'] or client.stopped:
                continue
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
            _record(file_avail, sha_map, root, root / 'positioning' / fn, pos_avail_ms)

        # 8. Deterministic full-universe (or targeted) C01 summaries loaded fast from SQLite!
        loaded = {l: cache.load_klines_bulk(active_syms, l, cutoff_ms=cutoff_ms, limit=intraday_ana[l]) for l in LANES}
        loaded_1d = cache.load_klines_bulk(bench_1d_present, '1d', cutoff_ms=cutoff_ms, limit=ana_depths['1d']) if bench_1d_present else {}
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
                    'bars': len(rows), 'last_close': rows[-1]['c'], 'last_close_ms': rows[-1]['ct'],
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
            if s in loaded_1d and loaded_1d[s]:
                primary[s]['1d'] = build_benchmark_1d_summary(loaded_1d[s], cutoff_ms)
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

        tick_map = {r['symbol']: r for r in snaps['ticker24h'] if isinstance(r, dict) and 'symbol' in r}
        movers = []
        for s in active_syms:
            raw_pct = (tick_map.get(s) or {}).get('priceChangePercent')
            try:
                pct_val = float(raw_pct)
                if math.isfinite(pct_val):
                    movers.append([s, pct_val])
            except (TypeError, ValueError):
                continue
        movers.sort(key=lambda x: (x[1], x[0]))
        cohort = set(taxonomy['top50_cohort'])
        cohort_movers = [row for row in movers if row[0] in cohort]

        universe_analysis = {
            'cutoff_ms': cutoff_ms, 'cutoff_utc': core.ms_iso_full(cutoff_ms),
            'sync_scope': sync_scope,
            'eligible_count': len(taxonomy['eligible_all']),
            'coin_count': len(taxonomy['eligible_coin']),
            'coin_pure_count': len(taxonomy['coin_pure']),
            'rwa_symbols': taxonomy['coin_rwa'],
            'rwa_gold_symbols': taxonomy['coin_rwa_gold'],
            'non_coin_symbols': taxonomy['index_symbols'],
            'cohort_count': len(taxonomy['top50_cohort']),
            'active_evaluated_symbols': len(active_syms),
            'coverage_summary': {
                'n_ok': sum(1 for l in LANES for s in active_syms if f'{s}:{l}' in mirror_rep),
                'n_expected': len(active_syms) * len(LANES),
            },
            'premium_summary': prem_sum,
            'active_scope_top10_movers_up': movers[-10:][::-1],
            'active_scope_top10_movers_down': movers[:10],
            'active_scope_movers_observed': len(movers),
            'cohort_top10_movers_up': cohort_movers[-10:][::-1],
            'cohort_top10_movers_down': cohort_movers[:10],
        }
        write_json(root / 'analysis' / 'universe_analysis.json', universe_analysis)
        write_json(root / 'analysis' / 'c01_digest.json', build_digest(universe_analysis, primary, broad, spot_sum, oi_summary, funding_summary_out, snaps['watermarks_utc']))
        anal_avail_ms = int(time.time() * 1000)
        for fn in ('universe_analysis.json', 'primary_btc_eth.json', 'broad_cohort_analysis.json', 'c01_digest.json'):
            _record(file_avail, sha_map, root, root / 'analysis' / fn, anal_avail_ms)

        snap_sum = {
            'run_id': run_id, 'cutoff_ms': cutoff_ms, 'cutoff_utc': core.ms_iso_full(cutoff_ms),
            'watermarks_utc': snaps['watermarks_utc'], 'eligible_count': len(taxonomy['eligible_all']),
            'coin_count': len(taxonomy['eligible_coin']), 'cohort_count': len(taxonomy['top50_cohort']),
            'sync_scope': sync_scope, 'active_symbols': active_syms,
        }
        write_json(root / 'raw' / 'snapshot_summary.json', snap_sum)
        _record(file_avail, sha_map, root, root / 'raw' / 'snapshot_summary.json', int(time.time() * 1000))

        acq_end_ms = int(time.time() * 1000)
        c01_spans.record('c01_total_routine', started_ms=acq_start_ms, ended_ms=acq_end_ms, stage='c01_pipeline', meta={'sync_scope': sync_scope})
        klines_ok = sync_rep['error_symbols'] == 0 and not sync_rep['stopped']
        report = {
            'schema': 'c01-acquisition-report-v1',
            'pipeline_version': '2.0',
            'run_id': run_id,
            'cutoff_ms': cutoff_ms,
            'cutoff_utc': core.ms_iso_full(cutoff_ms),
            'acquisition_start_ms': acq_start_ms,
            'acquisition_end_ms': acq_end_ms,
            'sync_scope': sync_scope,
            'suggested_analytical_scope': preflight_rep['suggested_analytical_scope'],
            'eligible_count': len(taxonomy['eligible_all']),
            'eligible_coin_count': len(taxonomy['eligible_coin']),
            'cohort_count': len(taxonomy['top50_cohort']),
            'active_symbols': active_syms,
            'universe_hash': taxonomy['universe_hash'],
            'klines_status': 'ok' if klines_ok else 'incomplete',
            'daily_benchmark_symbols': [b for b in benchmarks if b in taxonomy['eligible_all']],
            'spot_status': srep['status'],
            'positioning_errors': pos_errors,
            'cache_sync_summary': sync_rep,
            'file_available_ms': file_avail,
            'file_sha256': sha_map,
            'ledger_summary': client.ledger.summary() if client.ledger else None,
        }
        write_json(root / 'acquisition_report.json', report)
        return report
    finally:
        client.transport.close()

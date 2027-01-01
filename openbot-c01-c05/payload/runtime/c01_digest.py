"""Compact non-authoritative C01 evidence entry point; exact sources remain indexed."""


def _pick(obj, keys):
    return {k: obj[k] for k in keys if k in obj}


def _round(obj):
    # Display precision only, never used by analytical operations.
    if isinstance(obj, float):
        return float(format(obj, '.7g'))
    if isinstance(obj, list):
        return [_round(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _round(v) for k, v in obj.items()}
    return obj


def build_digest(universe, primary, broad, spot, oi, funding, watermarks, *, flow_qualification=None):
    u = _pick(universe, ('cutoff_ms', 'cutoff_utc', 'eligible_count', 'coin_count', 'non_coin_symbols', 'rwa_symbols', 'cohort_count', 'coverage_summary', 'active_scope_movers_observed', 'active_scope_top10_movers_up', 'active_scope_top10_movers_down', 'cohort_top10_movers_up', 'cohort_top10_movers_down'))
    prem = universe.get('premium_summary', {})
    u['premium_summary'] = _pick(prem, ('status', 'n_valid', 'n_eligible', 'raw_funding_comparability', 'funding_info_intervals', 'basis_pct_quantiles', 'raw_funding_sign', 'timestamp_min_ms', 'timestamp_max_ms', 'missing_eligible', 'funding_info_errors'))
    u['premium_summary']['funding_by_interval'] = {k: _pick(v, ('n', 'comparable', 'raw_pct_quantiles', 'top5', 'bottom5')) for k, v in prem.get('funding_by_interval', {}).items()}
    # A compact table across six independent benchmark perspectives, not a signal or rank.
    bench_cols = ['symbol','lane','status','bars','last_close_ms','close','ret6_pct','ret16_pct','ret32_pct','unsigned_eff16','range32_high','range32_low','range32_pos_pct','rrp32_past_only','SMA_ATR14_pct','quote_base_VWAP32']
    bench_rows = []; episodes = {}; daily_context = {}
    for symbol in ('BTCUSDT', 'ETHUSDT'):
        if symbol not in primary: continue
        for lane, v in primary[symbol].items():
            if lane == '1d':
                def dval(metric, key): return v.get(metric, {}).get(key)
                wk = v.get('weekly_derived') or {}
                lw = wk.get('latest_closed_week')
                cw = wk.get('current_week_progress')
                daily_context[symbol] = {
                    'status': v.get('status', 'unavailable'),
                    'bars': v.get('bars'),
                    'last_close_ms': v.get('last_close_ms'),
                    'last_close': v.get('last_close'),
                    'ret7_pct': dval('ret_7', 'ret_pct'),
                    'ret14_pct': dval('ret_14', 'ret_pct'),
                    'ret30_pct': dval('ret_30', 'ret_pct'),
                    'range30_high': dval('range_30', 'high'),
                    'range30_low': dval('range_30', 'low'),
                    'range30_pos_pct': dval('range_30', 'pos_pct'),
                    'range60_high': dval('range_60', 'high'),
                    'range60_low': dval('range_60', 'low'),
                    'range60_pos_pct': dval('range_60', 'pos_pct'),
                    'SMA_ATR14_pct': dval('atr_14', 'atr_pct'),
                    'quote_base_VWAP30': dval('vwap_30_qb', 'vwap'),
                    'weekly_status': wk.get('status'),
                    'latest_closed_week': lw,
                    'current_week_progress': cw,
                }
                continue
            def val(metric, key): return v.get(metric, {}).get(key)
            bench_rows.append([symbol,lane,v.get('status','available'),v.get('bars'),v.get('last_close_ms'),v.get('last_close'),val('ret_6','ret_pct'),val('ret_16','ret_pct'),val('ret_32','ret_pct'),val('eff_16','efficiency'),val('range_32','high'),val('range_32','low'),val('range_32','pos_pct'),val('range_pctile_32_past_only','percentile'),val('atr_14','atr_pct'),val('vwap_32_qb','vwap')])
            b = v.get('blocks', {})
            fields = ['from_open','to_open','ret_pct','quote_vol','taker_buy_quote_pct']
            episodes[f'{symbol}:{lane}'] = dict(step_intervals=b.get('step'), bars_per_block=b.get('step'), status=b.get('status'), columns=fields, rows=[[x.get(k) for k in fields] for x in b.get('blocks',[])],vol_split_24=v.get('vol_split_24'),block_note='All blocks in this table have equal bar count = bars_per_block; normalize per bar when comparing across unequal windows.')
    cols=['lane','window_intervals','offset','endpoint_open_ms','used','requested','advancing','declining','flat','median_ret_pct','p25_ret_pct','p75_ret_pct','median_pos_pct','benchmark_ret_pct','outperforming','underperforming','median_spread_pp']
    rows=[]; transitions={}
    for lane,v in broad.items():
        s=v['summary']
        for off,o in s['offsets'].items():
            rel=o.get('relative_to_benchmark_pp') or {}
            rows.append([lane,s['window_intervals'],off,o.get('endpoint_open_ms'),o.get('n_used'),o.get('n_requested'),o.get('advancing'),o.get('declining'),o.get('flat'),o.get('median_ret_pct'),o.get('p25_ret_pct'),o.get('p75_ret_pct'),o.get('median_pos_pct'),rel.get('benchmark_ret_pct'),rel.get('n_outperforming'),rel.get('n_underperforming'),rel.get('median_spread_pp')])
        transitions[lane]=_pick(v['transitions'],('status','from_offset','to_offset','shared_bars','overlap_pct','n_paired','sign_transitions','only_in_from','only_in_to'))
    oi_cols=['symbol','lane','status','last_timestamp_ms','qty_1_pct','usd_1_pct','qty_4_pct','usd_4_pct','qty_12_pct','usd_12_pct','cadence_matches_expected_1']
    oi_rows=[]; oi_qty_usd_divergences=[]
    for sym,lanes in oi.items():
        for lane,rec in lanes.items():
            changes=rec.get('changes',{})
            oi_rows.append([sym,lane,rec.get('status'),rec.get('last_timestamp_ms')]+[changes.get('last_'+n,{}).get(k) for n in ('1','4','12') for k in ('quantity_pct','usd_pct')]+[changes.get('last_1',{}).get('cadence_matches_expected')])
            for n in ('1','4','12'):
                ch=changes.get('last_'+n,{})
                qp=ch.get('quantity_pct'); up=ch.get('usd_pct')
                if isinstance(qp,(int,float)) and isinstance(up,(int,float)) and not isinstance(qp,bool) and not isinstance(up,bool) and qp!=0 and up!=0 and (qp>0)!=(up>0):
                    oi_qty_usd_divergences.append({'symbol':sym,'lane':lane,'window':'last_'+n,'quantity_pct':qp,'usd_pct':up})
    fund_cols=['symbol','status','modal_gap_hours','schedule_changed','last_time_open','settled_last_pct','recent_mean_pct_per_interval']
    fund_rows=[[s,v.get('status'),v.get('modal_gap_hours'),v.get('schedule_changed'),v.get('last_time_open'),v.get('all',{}).get('last_pct'),v.get('last_n',{}).get('mean_pct_per_interval')] for s,v in funding.items()]
    fq = dict(flow_qualification) if isinstance(flow_qualification, dict) else {'lane_4h': {'status': 'unqualified', 'qualified': False, 'substituted_with_lower_tf': False, 'lower_tf_opportunities_preserved': True}}
    if isinstance(fq.get('lane_4h'), dict):
        fq['lane_4h'].setdefault('substituted_with_lower_tf', False)
        fq['lane_4h'].setdefault('lower_tf_opportunities_preserved', True)
    return _round(dict(schema='c01-digest-v1',note='Rounded display overview only; no selection or independent verification. Windows in lane intervals. C01 SMA ATR14, OI qty and USD separate, funding per actual settlement interval. Full exact evidence in indexed originals; inspect targeted fields/episodes, not all JSON. Separate snapshot watermarks.',overview=dict(note="Rounded display only, lane intervals; missing metrics null; C01 SMA ATR14. Per-symbol rows, pivots and exact values in indexed source documents. For fuller benchmark chronology and positioning use digest fields episodes and positioning.",watermarks_utc=watermarks,universe=u,benchmarks=dict(columns=bench_cols,rows=bench_rows),daily_context=daily_context,benchmark_relationships={k:v for k,v in primary.items() if k not in ('BTCUSDT','ETHUSDT')},broad=dict(columns=cols,rows=rows,transitions=transitions),spot=spot,positioning_counts=dict(oi_symbols=len(oi),funding_symbols=len(funding)),flow_qualification=fq,epistemic_limits=dict(executed_delta_proves_intent_absorption_or_l2=False,note='Observations and inferences remain distinct; executed delta cannot prove intent, absorption, or resting L2.')),episodes=episodes,positioning=dict(oi=dict(columns=oi_cols,rows=oi_rows),oi_qty_usd_divergences=oi_qty_usd_divergences,funding=dict(columns=fund_cols,rows=fund_rows)),sources=['analysis/universe_analysis.json','analysis/primary_btc_eth.json','analysis/broad_cohort_analysis.json','spot/spot_summary.json','positioning/oi_summary.json','positioning/funding_history_summary.json','positioning/ratios_latest.json']))

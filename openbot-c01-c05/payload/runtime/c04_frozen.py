"""Read-only adapter to accepted evidence_snapshot.sqlite + existing chart/math.
Never accesses mutable market cache, network, or writes to frozen run artifacts.
The owner supplies a trusted manifest/root; an optional pinned SHA is recommended.
"""
import hashlib
import json
import os
import sqlite3
import re
import uuid
from pathlib import Path
from c04_context import read_json,sha256,_file
from market_cache import SNAPSHOT_SCHEMA_VERSION,MANIFEST_SCHEMA_VERSION
import comp01_core as core
import c03_math as cm
from analytical_microstructure import anchored_session_vwap, approximate_volume_profile, candle_taker_delta_proxy


class FrozenSnapshot:
    def __init__(self, run_dir, *, expected_run_id, expected_cutoff_ms, expected_sha256=None, cache_dir=None, enable_stamp_cache=True):
        self.root=Path(run_dir).resolve()
        # Optional shared read-only feature cache (C04 output area, never the
        # frozen run dir). Entries are keyed by snapshot digest + exact
        # request, so a hit is only served for the identical sealed snapshot.
        self.cache_dir=Path(cache_dir).resolve() if cache_dir else None
        self.verification_cache_hit=False
        manifest_path=_file(self.root,'run_manifest.json')
        manifest_bytes=manifest_path.read_bytes()
        manifest_sha=hashlib.sha256(manifest_bytes).hexdigest()
        m=json.loads(manifest_bytes.decode('utf-8-sig'))
        if m.get('schema')!=MANIFEST_SCHEMA_VERSION or m.get('run_id')!=expected_run_id or m.get('cutoff_ms')!=expected_cutoff_ms:
            raise ValueError('snapshot manifest identity mismatch')
        info=m['evidence_snapshot']
        if info.get('file')!='evidence_snapshot.sqlite':raise ValueError('unexpected snapshot path')
        self.path=_file(self.root,'evidence_snapshot.sqlite')
        if expected_sha256 is not None and info.get('sha256')!=expected_sha256:raise ValueError('snapshot digest mismatch')
        stat=self.path.stat()
        if stat.st_size!=info['size_bytes']:raise ValueError('snapshot size mismatch')
        # immutable avoids journals/writes; legitimate frozen file only. Refuse sidecars.
        if any(Path(str(self.path)+s).exists() for s in ('-wal','-shm','-journal')):raise ValueError('snapshot not sealed')
        stamp_key=None
        stamp_hit=False
        self.digest=sha256(self.path)
        if self.digest!=info['sha256']:raise ValueError('snapshot digest mismatch')
        if enable_stamp_cache and self.cache_dir is not None:
            stamp_obj={
                'stamp_contract':3,
                'path':str(self.path),
                'st_dev':stat.st_dev,
                'st_ino':stat.st_ino,
                'st_size':stat.st_size,
                'st_mtime_ns':stat.st_mtime_ns,
                'st_ctime_ns':stat.st_ctime_ns,
                'content_fp':self.digest,
                'manifest_sha256':manifest_sha,
                'run_id':expected_run_id,
                'cutoff_ms':expected_cutoff_ms,
                'expected_sha256':expected_sha256,
                'info_sha256':info['sha256'],
                'kline_rows':info['kline_rows'],
                'snapshot_schema':SNAPSHOT_SCHEMA_VERSION,
            }
            stamp_key=hashlib.sha256(json.dumps(stamp_obj,sort_keys=True,ensure_ascii=False).encode('utf-8')).hexdigest()
            sp=self.cache_dir/f'snapshot_stamp_{stamp_key}.json'
            if sp.is_file():
                try:
                    rec=json.loads(sp.read_text(encoding='utf-8'))
                    if (rec.get('stamp_key')==stamp_key
                            and rec.get('content_fp')==self.digest
                            and rec.get('digest')==info['sha256']
                            and rec.get('kline_rows')==info['kline_rows']):
                        stamp_hit=True
                except (OSError,ValueError,TypeError):
                    stamp_hit=False
        self.verification_cache_hit=stamp_hit
        self.db=sqlite3.connect(self.path.as_uri()+'?mode=ro&immutable=1',uri=True)
        self.run_id=expected_run_id;self.cutoff=expected_cutoff_ms
        try:
            self.db.execute('PRAGMA query_only=ON')
            meta=dict(self.db.execute('SELECT key,value FROM snapshot_meta'))
            if meta.get('schema')!=SNAPSHOT_SCHEMA_VERSION or meta.get('run_id')!=self.run_id or meta.get('cutoff_ms')!=str(self.cutoff):raise ValueError('snapshot metadata mismatch')
            if not stamp_hit:
                count,future=self.db.execute('SELECT count(*),coalesce(sum(close_time_ms>?),0) FROM klines',(self.cutoff,)).fetchone()
                if future or count!=info['kline_rows']:raise ValueError('snapshot row count/future bar mismatch')
                if stamp_key is not None and self.cache_dir is not None:
                    tmp = self.cache_dir/f'.stamp.{uuid.uuid4().hex[:12]}.tmp'
                    try:
                        self.cache_dir.mkdir(parents=True,exist_ok=True)
                        with tmp.open('x',encoding='utf-8',newline='\n') as f:
                            f.write(json.dumps({'stamp_key':stamp_key,'content_fp':self.digest,'digest':self.digest,'kline_rows':count,'run_id':self.run_id,'cutoff_ms':self.cutoff},ensure_ascii=False)+'\n');f.flush();os.fsync(f.fileno())
                        tmp.replace(self.cache_dir/f'snapshot_stamp_{stamp_key}.json')
                    except (OSError,ValueError,TypeError):
                        pass
                    finally:
                        try:
                            tmp.unlink(missing_ok=True)
                        except OSError:
                            pass
        except BaseException:self.db.close();raise
    def _cache_key(self,op,**kw):
        raw=json.dumps({'snapshot':self.digest,'op':op,**kw},sort_keys=True,ensure_ascii=False).encode()
        return hashlib.sha256(raw).hexdigest()
    def _cache_get(self,key):
        if self.cache_dir is None:return None
        p=self.cache_dir/(key+'.json')
        try:
            obj=json.loads(p.read_text(encoding='utf-8'))
        except (OSError,ValueError):
            return None
        if not isinstance(obj,dict) or obj.get('snapshot_sha256')!=self.digest or not isinstance(obj.get('result'),dict):
            return None
        return obj['result']
    def _cache_put(self,key,result):
        if self.cache_dir is None:return
        tmp = self.cache_dir/f'.{uuid.uuid4().hex[:12]}.tmp'
        try:
            self.cache_dir.mkdir(parents=True,exist_ok=True)
            with tmp.open('x',encoding='utf-8',newline='\n') as f:
                f.write(json.dumps({'snapshot_sha256':self.digest,'result':result},ensure_ascii=False,allow_nan=False)+'\n');f.flush();os.fsync(f.fileno())
            tmp.replace(self.cache_dir/(key+'.json'))
        except (OSError,ValueError,TypeError):
            pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    def symbol_filters(self, symbol):
        """Return exact exchange filters from sealed snapshot exchange_info if present; never guess."""
        sym = str(symbol or '').upper()
        if not sym:
            return {'tick_size': None, 'lot_size': None, 'min_notional_usd': None, 'filter_source': 'missing'}
        payload = None
        # 1. Check kv_evidence table for exchange_info / exchangeInfo
        try:
            con = self._conn()
            for key in ('exchange_info', 'exchangeInfo'):
                row = con.execute('SELECT value_json FROM kv_evidence WHERE key=?', (key,)).fetchone()
                if row and row[0]:
                    payload = json.loads(row[0])
                    break
        except Exception:
            payload = None
        # 2. Fallback to sealed exchange_info.json in run_dir if present
        if payload is None:
            ei_path = self.root / 'exchange_info.json'
            if ei_path.is_file():
                try:
                    payload = json.loads(ei_path.read_text(encoding='utf-8'))
                except Exception:
                    payload = None
        if not isinstance(payload, dict):
            return {'tick_size': None, 'lot_size': None, 'min_notional_usd': None, 'filter_source': 'missing'}
        symbols_list = payload.get('symbols') if isinstance(payload.get('symbols'), list) else []
        match = next((s for s in symbols_list if isinstance(s, dict) and str(s.get('symbol') or '').upper() == sym), None)
        if not isinstance(match, dict):
            return {'tick_size': None, 'lot_size': None, 'min_notional_usd': None, 'filter_source': 'missing'}
        tick_size = None
        lot_size = None
        min_notional = None
        for f in (match.get('filters') or []):
            if not isinstance(f, dict):
                continue
            ft = str(f.get('filterType') or '').upper()
            if ft == 'PRICE_FILTER' and f.get('tickSize') is not None:
                try:
                    v = float(f['tickSize'])
                    if v > 0:
                        tick_size = v
                except (TypeError, ValueError):
                    pass
            elif ft == 'LOT_SIZE' and f.get('stepSize') is not None:
                try:
                    v = float(f['stepSize'])
                    if v > 0:
                        lot_size = v
                except (TypeError, ValueError):
                    pass
            elif ft in ('MIN_NOTIONAL', 'NOTIONAL'):
                raw_mn = f.get('notional') if f.get('notional') is not None else f.get('minNotional')
                if raw_mn is not None:
                    try:
                        v = float(raw_mn)
                        if v > 0:
                            min_notional = v
                    except (TypeError, ValueError):
                        pass
        if tick_size is None and lot_size is None and min_notional is None:
            return {'tick_size': None, 'lot_size': None, 'min_notional_usd': None, 'filter_source': 'missing'}
        return {
            'tick_size': tick_size,
            'lot_size': lot_size,
            'min_notional_usd': min_notional,
            'filter_source': 'snapshot_exchange_info',
        }

    def close(self):self.db.close()
    def __enter__(self):return self
    def __exit__(self,*args):self.close()
    def bars(self,symbol,lane,limit=96,*,max_limit=240):
        if not isinstance(symbol,str) or not re.fullmatch(r'[A-Z0-9]{2,30}',symbol) or lane not in ('1d','4h','1h','15m') or type(limit) is not int or not 1<=limit<=int(max_limit):raise ValueError('invalid symbol/lane/window')
        rows=self.db.execute('SELECT open_time_ms,close_time_ms,o,h,l,c,v,qv,tb,tq,trade_count FROM klines WHERE symbol=? AND lane=? AND close_time_ms<=? ORDER BY open_time_ms DESC LIMIT ?',(symbol,lane,self.cutoff,limit)).fetchall()
        result=[dict(zip(('t','ct','o','h','l','c','v','qv','tb','tq','tc'),r)) for r in reversed(rows)]
        if not result:raise ValueError('closed history unavailable')
        if core._window_error(result,expected_step=core.IV_MS[lane]):raise ValueError('invalid/noncontiguous closed window')
        return result
    def bars_between(self,symbol,lane,after_ms,through_ms):
        """Closed bars with after_ms < close_time_ms <= through_ms from this sealed snapshot (host reassessment evidence)."""
        if not isinstance(symbol,str) or not re.fullmatch(r'[A-Z0-9]{2,30}',symbol) or lane not in ('1d','4h','1h','15m') or type(after_ms) is not int or type(through_ms) is not int or not (0<=after_ms<through_ms<=self.cutoff):raise ValueError('invalid reassessment window')
        rows=self.db.execute('SELECT open_time_ms,close_time_ms,o,h,l,c,v,qv,tb,tq,trade_count FROM klines WHERE symbol=? AND lane=? AND close_time_ms>? AND close_time_ms<=? ORDER BY open_time_ms ASC',(symbol,lane,after_ms,through_ms)).fetchall()
        result=[dict(zip(('t','ct','o','h','l','c','v','qv','tb','tq','tc'),r)) for r in rows]
        if result and core._window_error(result,expected_step=core.IV_MS[lane]):raise ValueError('noncontiguous reassessment window in frozen snapshot')
        return result
    def measures(self,symbol,lane,limit=96):
        _key=self._cache_key('measures',symbol=symbol,lane=lane,limit=limit)
        _hit=self._cache_get(_key)
        if _hit is not None:return _hit
        rows=self.bars(symbol,lane,limit)
        result={'run_id':self.run_id,'cutoff_ms':self.cutoff,'snapshot_sha256':self.digest,'symbol':symbol,'lane':lane,'bars':len(rows),'last_close_ms':rows[-1]['ct'],'last_close':rows[-1]['c'],
                'wilder_atr':cm.wilder_atr(rows,14,self.cutoff),'signed_efficiency':cm.signed_efficiency(rows,16,self.cutoff),'strict_swings':cm.strict_swings_causal(rows,3,self.cutoff),
                'note':'Measured on requested frozen window; not full C03 metric parity or selection.'}
        self._cache_put(_key,result);return result
    def _oi_series(self,symbol,lane):
        if lane not in ('1h','4h'): return None,None
        row=self.db.execute("SELECT payload_json FROM kv_evidence WHERE kind='positioning' AND key=?",(f'oihist_{symbol}_{lane}',)).fetchone()
        if not row: return None,None
        obj=json.loads(row[0]); items=obj if isinstance(obj,list) else (obj.get('data') if isinstance(obj,dict) else None)
        if not isinstance(items,list) or not items: return None,None
        series=[{'ts':int(it['timestamp']),'qty':float(it['sumOpenInterest'])} for it in items if isinstance(it,dict) and type(it.get('timestamp')) is int and it['timestamp']<=self.cutoff and it.get('sumOpenInterest') is not None]
        if len(series)<2: return None,None
        unit=symbol[:-4] if symbol.endswith('USDT') else 'contracts'
        return series,unit

    def microstructure(self,symbol,lane,limit=None,*,vp_bins=24,delta_window=32):
        default_limits={'15m':672,'1h':168,'4h':42,'1d':30}
        eff_limit=default_limits.get(lane,168) if limit is None else int(limit)
        _key=self._cache_key('microstructure',symbol=symbol,lane=lane,limit=eff_limit,vp_bins=vp_bins,delta_window=delta_window)
        _hit=self._cache_get(_key)
        if _hit is not None:return _hit
        rows=self.bars(symbol,lane,eff_limit,max_limit=672)
        result={
            'run_id':self.run_id,'cutoff_ms':self.cutoff,'snapshot_sha256':self.digest,
            'symbol':symbol,'lane':lane,'bars':len(rows),'last_close_ms':rows[-1]['ct'],
            'anchored_vwap_daily':anchored_session_vwap(rows,anchor_kind='daily_utc',cutoff_ms=self.cutoff),
            'anchored_vwap_weekly':anchored_session_vwap(rows,anchor_kind='weekly_utc',cutoff_ms=self.cutoff),
            'approx_volume_profile':approximate_volume_profile(rows,bins=vp_bins,cutoff_ms=self.cutoff),
            'taker_delta_proxy':candle_taker_delta_proxy(rows,window_bars=delta_window,cutoff_ms=self.cutoff),
        }
        self._cache_put(_key,result);return result

    def structure(self, symbol, lane=None, *, on_demand=None, decision_ms=None):
        """Read snapshot-bound causal structural evidence for a symbol (never mutable market cache)."""
        import structural_evidence as _se
        if not isinstance(symbol, str) or not re.fullmatch(r'[A-Z0-9]{2,30}', symbol):
            raise ValueError('invalid symbol')
        if lane is not None and lane not in ('1d', '4h', '1h', '15m'):
            raise ValueError('invalid lane')
        row = self.db.execute("SELECT payload_json FROM kv_evidence WHERE kind='external' AND key=?", ('c01_structural_symbol:' + symbol,)).fetchone()
        source_mode = 'snapshot_structural_index'
        s_data = json.loads(row[0]).get('data') if row else None
        row = None if s_data is not None else self.db.execute("SELECT payload_json FROM kv_evidence WHERE kind='external' AND key='c01_structural_index'").fetchone()
        if row:
            obj = json.loads(row[0])
            idx = obj.get('data') if isinstance(obj, dict) and 'data' in obj else obj
            if isinstance(idx, dict) and idx.get('schema') == _se.INDEX_SCHEMA_VERSION and idx.get('cutoff_ms') == self.cutoff:
                s_data = (idx.get('symbols') or {}).get(symbol)
        if s_data is None:
            # Backward-compatible fallback for pre-G2 immutable snapshots: compute strictly from snapshot-bound closed bars
            source_mode = 'snapshot_bars_computed'
            target_lanes = [lane] if lane else ['4h', '1h', '15m']
            s_data = {}
            for ln in target_lanes:
                try:
                    b_rows = self.bars(symbol, ln, 240, max_limit=288)
                    s_data[ln] = _se.compute_symbol_lane_structure(
                        b_rows, symbol=symbol, lane=ln, cutoff_ms=self.cutoff, input_available_ms=None
                    )
                except ValueError:
                    s_data[ln] = {'quality': 'unavailable', 'reason': 'snapshot_bars_unavailable', 'lane': ln}
        if source_mode == 'snapshot_bars_computed':
            # No historical receipt provenance in this legacy snapshot. Do not backdate availability.
            def clear_availability(obj):
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k in ('available_ms','reference_available_ms'): obj[k] = None
                        else: clear_availability(v)
                elif isinstance(obj, list):
                    for v in obj: clear_availability(v)
            clear_availability(s_data)
        if decision_ms is not None:
            s_data = {ln: (rec if isinstance(rec, dict) and type(rec.get('available_ms')) is int
                           and rec['available_ms'] <= decision_ms
                           else {'quality':'unavailable','reason':'availability_not_proven_at_decision','lane':ln})
                      for ln, rec in s_data.items()}
        sel_lanes = [lane] if lane else [ln for ln in ('4h', '1h', '15m') if ln in s_data]
        out = {
            'run_id': self.run_id,
            'cutoff_ms': self.cutoff,
            'snapshot_sha256': self.digest,
            'symbol': symbol,
            'source_mode': source_mode,
            'lanes': {ln: s_data.get(ln) for ln in sel_lanes},
        }
        if isinstance(on_demand, dict) and on_demand:
            od_lane = on_demand.get('lane') or (sel_lanes[0] if sel_lanes else '1h')
            od_kind = str(on_demand.get('kind') or '').lower()
            srec = s_data.get(od_lane) or {}
            if srec.get('quality') == 'unavailable' or not srec:
                out['on_demand'] = {'status':'unavailable','reason':'qualified lane unavailable'}
                return out
            if od_kind == 'eqh_eql':
                out['on_demand'] = _se.derive_eqh_eql((srec.get('swings') or {}).get('recent') or [], tolerance_bps=float(on_demand.get('tolerance_bps', 15.0)))
            elif od_kind == 'ifvg':
                out['on_demand'] = _se.derive_ifvg_context(srec.get('fvgs') or {})
            elif od_kind == 'breaker':
                out['on_demand'] = _se.derive_breaker_context(srec.get('breaks') or {})
            elif od_kind == 'ob_origin' and on_demand.get('origin_bar_close_ms') is not None:
                b_rows = self.bars(symbol, od_lane, 240, max_limit=288)
                out['on_demand'] = _se.derive_ob_origin_geometry(
                    b_rows,
                    origin_bar_close_ms=int(on_demand['origin_bar_close_ms']),
                    cutoff_ms=self.cutoff,
                    lookback_bars=int(on_demand.get('lookback_bars', 3)),
                )
            elif od_kind == 'dealing_range' and on_demand.get('anchor_low') is not None and on_demand.get('anchor_high') is not None:
                px = (srec.get('flat') or {}).get('close')
                out['on_demand'] = _se.derive_dealing_range_position(px, float(on_demand['anchor_low']), float(on_demand['anchor_high']))
            else:
                out['on_demand'] = {'status': 'invalid_on_demand_request', 'kind': od_kind}
        return out

    def chart(self,symbol,lane,output,limit=96,*,include_oi=True,include_approx_overlays=True,enhanced=False,profile_card=None,flow_card=None,cvd_series=None):
        from chart_renderer import render_market_chart, render_microstructure_chart
        rows=self.bars(symbol,lane,limit)
        if len(rows)<10:raise ValueError('at least ten closed bars required for chart')
        p=Path(output).absolute()
        if p.suffix.lower()!='.png' or p.exists() or p.is_symlink() or self.root==p.resolve() or self.root in p.resolve().parents:raise ValueError('chart output must be new PNG outside frozen run')
        p.parent.mkdir(parents=True,exist_ok=True)
        oi_series,oi_unit=self._oi_series(symbol,lane) if include_oi else (None,None)
        if enhanced:
            from analytical_microstructure import build_chart_evidence_contract
            daily = None
            if include_approx_overlays:
                anchor_limits = {'15m': 672, '1h': 168, '4h': 42, '1d': 30}
                try:
                    anchor_rows = self.bars(symbol, lane, max(limit, anchor_limits[lane]), max_limit=672)
                except ValueError:
                    anchor_rows = rows
                daily = anchored_session_vwap(anchor_rows, anchor_kind='daily_utc', cutoff_ms=self.cutoff)
            evidence = build_chart_evidence_contract(
                symbol, flow_card=flow_card, profile_card=profile_card,
                cvd_series=cvd_series, oi_rows=oi_series, vwap_series=daily,
                observation_cutoff_ms=self.cutoff,
            )
            result = render_microstructure_chart(
                evidence, p, ohlcv_bars=rows, timeframe=lane, oi_series=oi_series,
                oi_unit=oi_unit, observation_cutoff_ms=self.cutoff,
            )
            result.update(snapshot_sha256=self.digest, source_run_id=self.run_id, source_last_close_ms=rows[-1]['ct'])
            return result
        approx_overlays=None
        if include_approx_overlays:
            anchor_limits={'15m':672,'1h':168,'4h':42,'1d':30}
            try:
                anchor_rows=self.bars(symbol,lane,max(limit,anchor_limits.get(lane,168)),max_limit=672)
            except ValueError:
                anchor_rows=rows
            d_vw=anchored_session_vwap(anchor_rows,anchor_kind='daily_utc',cutoff_ms=self.cutoff)
            w_vw=anchored_session_vwap(anchor_rows,anchor_kind='weekly_utc',cutoff_ms=self.cutoff)
            vp_a=approximate_volume_profile(rows,bins=24,cutoff_ms=self.cutoff)
            approx_overlays={
                'd_vwap':d_vw.get('vwap') if d_vw.get('status')=='ok' else None,
                'w_vwap':w_vw.get('vwap') if w_vw.get('status')=='ok' else None,
                'approx_poc':vp_a.get('poc') if vp_a.get('status')=='bar_approximated' else None,
                'approx_vah':vp_a.get('vah') if vp_a.get('status')=='bar_approximated' else None,
                'approx_val':vp_a.get('val') if vp_a.get('status')=='bar_approximated' else None,
            }
        result=render_market_chart(rows,p,symbol=symbol,timeframe=lane,cutoff_ms=self.cutoff,oi_series=oi_series,oi_unit=oi_unit,approx_overlays=approx_overlays)
        lims=['Bar-approximated VP/VWAP overlays are derived from closed OHLCV bars, not tick-reconciled orderflow.','PNG creation is not proof of model image access.']
        if include_oi and oi_series is None: lims.insert(0,'OI history unavailable in frozen snapshot for this symbol/lane.')
        result.update(snapshot_sha256=self.digest,source_run_id=self.run_id,source_last_close_ms=rows[-1]['ct'],limitations=lims)
        return result

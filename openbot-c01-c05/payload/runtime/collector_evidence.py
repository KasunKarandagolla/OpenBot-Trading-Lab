"""Read-only, run-pinned bridge to authenticated V3 collector cache.
No exchange or cloud requests from research tools. All results diagnostic until
a future independently qualified promotion contract is installed.
"""
import hashlib
import json
import re
import sqlite3
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
import collector_client as wire

SUPPORT_ONLY = 'collector_supporting_only'
TOOLS = frozenset(('collector_market', 'collector_cards'))
CACHE_NAME = 'jackal_market_v3.sqlite3'
V4_CACHE_NAME = 'collector_v4.sqlite3'

def cache_path(state_dir):
    """Deterministically resolve the active collector cache, preferring a valid V4 WAL DB over legacy V3."""
    base = Path(state_dir).resolve()
    v4p = base / V4_CACHE_NAME
    if v4p.is_file() and not v4p.is_symlink():
        try:
            import collector_v4 as _v4
            if _v4.detect_db_schema(v4p) == 'v4':
                return v4p
        except Exception:
            pass
    return base / CACHE_NAME

def _stamp(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError('collector cache absent or unsafe')
    # Client uses DELETE journaling; do not read concurrently with a writer,
    # or treat a crash journal / WAL as a committed generation.
    if any(Path(str(path)+x).exists() for x in ('-journal','-wal','-shm')):
        raise ValueError('collector cache has pending transaction')
    s=path.stat()
    return [s.st_size,s.st_mtime_ns,s.st_ctime_ns]

@contextmanager
def _open(path):
    path=Path(path)
    stamp=_stamp(path)
    db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield db,stamp
        if _stamp(path)!=stamp:
            raise ValueError('collector cache changed during read')
    finally:
        db.close()

def _manifest(db):
    items=[json.loads(body) for shard,body in db.execute('SELECT shard,body FROM manifests ORDER BY shard')]
    wire.validate_manifests(items)
    if len({m['boot_id'] for m in items})!=2:
        raise ValueError('collector boot identities must differ')
    for m in items:
        if not isinstance(m['universe_sha256'],str) or not re.fullmatch('[0-9a-f]{64}',m['universe_sha256']):
            raise ValueError('collector universe digest invalid')
        if type(m.get('reported_ms')) is not int or not 0<m['reported_ms']<=int(time.time()*1000)+1000:
            raise ValueError('collector report clock invalid')
    raw=json.dumps(items,sort_keys=True,separators=(',',':')).encode()
    return items,hashlib.sha256(raw).hexdigest()

def _receipt_digest(db):
    h=hashlib.sha256();n=0
    for row in db.execute('SELECT shard,boot,lane,id,digest,start FROM receipts ORDER BY shard,boot,lane,id'):
        h.update(json.dumps(row,separators=(',',':')).encode()+b'\n');n+=1
    return h.hexdigest(),n

def bind(path):
    """Bind Collector V4 WAL database read-only (preferred) or legacy V3 archival cache."""
    try:
        import collector_v4 as _v4
        if _v4.detect_db_schema(path) == 'v4':
            reader = _v4.open_v4(path)
            st = reader.status()
            return dict(
                status='v4_bound_readonly',
                schema_version=st['schema_version'],
                generation=st['generation'],
                db_path=st['db_path'],
                read_only=True,
                manifests=st['manifests'],
                receipt_count=st['receipt_count'],
                unresolved_gaps=st['unresolved_gaps'],
                quarantine_events=st['quarantine_events'],
                disk=st['disk'],
                bound_ms=st['checked_ms'],
                production_routable=False,
            )
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, RuntimeError):
        return dict(status='unavailable', reason='invalid_or_unreadable_v4_collector_cache', production_routable=False)
    try:
        with _open(path) as (db,stamp):
            ms,mhash=_manifest(db);rh,n=_receipt_digest(db)
            return dict(status='pinned',stamp=stamp,manifest_sha256=mhash,receipts_sha256=rh,
                        receipt_count=n,universe_count=ms[0]['universe_count'],universe_sha256=ms[0]['universe_sha256'],
                        shards=[dict(shard=m['shard'],boot_id=m['boot_id'],phase=m['phase'],reported_ms=m['reported_ms'],
                                     assigned_count=m['assigned_count']) for m in ms],
                        bound_ms=int(time.time()*1000),production_routable=False)
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
        return dict(status='unavailable',reason='missing_invalid_or_busy_collector_cache',production_routable=False)

def _rows(db,m,symbol,lane,start,end):
    lineage=[]
    def read():
        q='SELECT start,payload FROM rows WHERE shard=? AND boot=? AND lane=? AND symbol=? AND start>=? AND start<? ORDER BY start'
        for ts,blob in db.execute(q,(m['shard'],m['boot_id'],lane,symbol,start,end)):
            dec=zlib.decompressobj()
            raw=dec.decompress(blob,8*1024*1024+1)
            if len(raw)>8*1024*1024 or not dec.eof or dec.unused_data:
                raise ValueError('invalid cached row compression')
            rec=json.loads(raw);wire.validate_record(rec,lane,ts,{symbol})
            ids=[]
            if lane!='daily':
                # One timestamp may have multiple segments. Preserve all matching
                # verified receipt candidates rather than invent a unique mapping.
                for sid,dig in db.execute('SELECT id,digest FROM receipts WHERE shard=? AND boot=? AND lane=? AND id>=? AND id<? AND start=? ORDER BY id',(m['shard'],m['boot_id'],lane,f'minute-{ts:013}-',f'minute-{ts+1:013}-',ts)):
                    match=wire.ID.fullmatch(sid)
                    if not match or match[2]!=m['boot_id'] or match[4]!=dig or int(match[1])!=ts:
                        raise ValueError('invalid segment receipt')
                    ids.append(sid)
                if not ids:raise ValueError('cached observation lacks segment receipt')
            lineage.append([ts,hashlib.sha256(raw).hexdigest(),ids])
            yield rec
    return read(),lineage

def _unavailable(symbol,lane,start,end,reason):
    return dict(symbol=symbol,status='unavailable',quality='unavailable',lane=lane,start_ms=start,end_ms=end,
                expected_minutes=(end-start)//wire.M,observed_minutes=0,buy_units=None,sell_units=None,
                delta_units=None,vwap_fraction=None,profile=None,profile_available=False,
                reason=reason,production_routable=False)

def query(path,binding,scope,lane,start,end,cutoff,*,detail=False,broad=False):
    if lane not in wire.LANES or (broad and lane!='flow'):
        raise ValueError('invalid collector lane')
    step=wire.LANES[lane]
    if type(start) is not int or type(end) is not int or start<0 or end<=start or start%step or end%step or end>cutoff+1:
        raise ValueError('collector window must align to lane and end at/before closed research cutoff')
    max_span=wire.DAY if broad else (31*wire.DAY if lane=='daily' else 2*wire.DAY)
    if end-start>max_span or not scope or len(scope)!=len(set(scope)) or (not broad and len(scope)>16) or (detail and (broad or len(scope)!=1)):
        raise ValueError('collector query bounds')
    def missing(reason):
        return [_unavailable(s,lane,start,end,reason) for s in scope]
    if binding and binding.get('status') == 'v4_bound_readonly':
        try:
            import collector_v4 as _v4
            v4_path = binding.get('db_path') or path
            reader = _v4.open_v4(v4_path)
            return reader.summarize_window(
                scope=list(scope),
                lane=lane,
                start_ms=start,
                end_ms=end,
                cutoff_ms=cutoff,
                detail=detail,
                broad=broad,
            )
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):
            return missing('v4_collector_query_failed_or_unavailable')
    if not binding or binding.get('status')!='pinned':
        return missing('collector_disabled_or_unavailable_at_run_start')
    try:
        with _open(path) as (db,stamp):
            if stamp!=binding['stamp']:raise ValueError('cache generation changed')
            ms,mhash=_manifest(db)
            if mhash!=binding['manifest_sha256']:raise ValueError('cache manifest changed')
            if _receipt_digest(db)!=(binding['receipts_sha256'],binding['receipt_count']):raise ValueError('cache receipts changed')
            owners={s:m for m in ms for s in m['assigned_symbols']}
            out=[]
            for sym in scope:
                m=owners.get(sym)
                if not m:
                    out.append(_unavailable(sym,lane,start,end,'symbol_not_in_collector_manifest'));continue
                try:
                    rows,lineage=_rows(db,m,sym,lane,start,end)
                    q=wire.summarize(rows,lane,start,end,detail)
                    if not q['records']:
                        out.append(_unavailable(sym,lane,start,end,'no_retained_records_for_pinned_boot_and_window'));continue
                    q.update(symbol=sym,lane=lane,shard=m['shard'],boot_id=m['boot_id'],
                             source_reported_ms=m['reported_ms'],source_phase=m['phase'],
                             status='evaluated' if q['quality']=='observed_contiguous_not_reconciled' else 'insufficient',
                             source_class='collector_binance_usdm_aggtrade',source_degraded=m.get('qualification_degraded'),
                             proof_rows=len(lineage),
                             proof_sha256=hashlib.sha256(json.dumps(lineage,separators=(',',':')).encode()).hexdigest(),
                             proof_note='daily derived row digests; source segments may have aged out' if lane=='daily' else 'cached row digests plus matching segment receipt IDs; not exchange reconciliation')
                    total=q['buy_units']+q['sell_units']
                    q['delta_fraction']=[q['delta_units'],total] if total else None
                    if q['grid']:
                        ps,qs,tick=q['grid']
                        # Exact integer ratios remain canonical. Convenient
                        # float projections are display-only.
                        q['vwap_price_display']=q['vwap_fraction'][0]/q['vwap_fraction'][1]/10**ps if q['vwap_fraction'] else None
                        if q['profile']:
                            q['profile_prices_display']={k:q['profile'][k]/10**ps for k in ('poc','vah','val')}
                    if lineage:
                        q['proof_first']=lineage[0];q['proof_last']=lineage[-1]
                    if detail:q['proof']=lineage
                    else:q.pop('levels',None);q.pop('cvd',None)
                    out.append(q)
                except (ValueError,TypeError,KeyError,OverflowError,zlib.error):
                    out.append(_unavailable(sym,lane,start,end,'invalid_cached_window'))
            return out
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
        return missing('collector_cache_changed_or_unavailable; do_not_resync_inside_run')


# --- Collector V4 read-only integration (WAL-safe, lossless, gap-aware) ---

def v4_cache_path(state_dir):
    return Path(state_dir).resolve() / V4_CACHE_NAME

def open_v4(path, **kwargs):
    import collector_v4 as _v4
    return _v4.open_v4(path, **kwargs)

def detect_schema(path):
    import collector_v4 as _v4
    return _v4.detect_db_schema(path)

def bind_auto(path, **kwargs):
    """Bind a V4 WAL database read-only (preferred) or fall back to legacy V3 archival DB."""
    import collector_v4 as _v4
    schema = _v4.detect_db_schema(path)
    if schema == 'v4':
        reader = _v4.open_v4(path, **kwargs)
        st = reader.status()
        return {
            'status': 'v4_bound_readonly',
            'schema_version': st['schema_version'],
            'generation': st['generation'],
            'db_path': st['db_path'],
            'read_only': True,
            'production_routable': False,
            'manifests': st['manifests'],
            'unresolved_gaps': st['unresolved_gaps'],
            'quarantine_events': st['quarantine_events'],
            'disk': st['disk'],
        }
    return bind(path)

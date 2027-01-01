"""Operator-supplied explicit history scope; fixed cutoff; immutable run-local result handles."""
import hashlib
import json
import os
from pathlib import Path
import time
import uuid
import comp01_core as core
from c03_acquisition import valid_symbol

LANES=('4h','1h','15m')
STATUS=('evaluated','insufficient','invalid','unavailable','not_evaluated')


def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def json_text(value):return json.dumps(value,ensure_ascii=False,allow_nan=False,indent=1)
def write_json(path,value,*,compact=False):
    # Keep the temporary sibling independent of the potentially long destination name.
    # Exclusive create + fsync + bounded replace retries mirror the other P01 atomic
    # writers so transient Windows locks cannot corrupt or wedge shared state files.
    path=Path(path);tmp=path.with_name('.'+uuid.uuid4().hex[:12]+'.tmp')
    try:
        with tmp.open('x',encoding='utf-8',newline='\n') as fh:
            fh.write((json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(',',':')) if compact else json_text(value))+'\n');fh.flush();os.fsync(fh.fileno())
        last_err=None
        for attempt in range(5):
            try:
                tmp.replace(path);last_err=None;break
            except PermissionError as exc:
                last_err=exc;time.sleep(0.05*(attempt+1))
        if last_err is not None:raise last_err
    finally:
        tmp.unlink(missing_ok=True)


def prepare_manifest(history_dir,symbols,cutoff_ms,output,mode='archive_reconstruction',available_ms=None,metadata=None,run_id=None):
    """Inventory is operator asserted, not historical proof. Strict mode requires availability.
    Inputs must be flat C01 CSV filenames. Source hashes bind exact retained revisions.
    """
    core._integer(cutoff_ms,'cutoff_ms',0)
    if mode not in ('archive_reconstruction','live_closed','strict_asof'):raise ValueError('unknown mode')
    if mode=='strict_asof' and (type(available_ms)!=int or available_ms>cutoff_ms):raise ValueError('strict as-of requires verified availability at/before cutoff')
    if not symbols or len(symbols)!=len(set(symbols)) or not all(valid_symbol(s) for s in symbols):raise ValueError('explicit unique symbols')
    root=Path(history_dir).resolve(); entries=[]
    for s in symbols:
        for lane in LANES:
            p=root/f'klines_{s}_{lane}.csv'
            if p.is_file():entries.append(dict(symbol=s,lane=lane,file=p.name,sha256=digest(p),available_ms=available_ms))
    obj=dict(schema='c03-evidence-v1',mode=mode,source='Binance USD-M via operator retained C01 CSVs',cutoff_ms=cutoff_ms,
             history_root=str(root),symbols=symbols,metadata=metadata or {},entries=entries,created_ms=int(time.time()*1000),
             availability_note='operator asserts input identity and availability; archive reconstruction is not strict point-in-time proof')
    if run_id is not None:obj['run_id']=run_id
    write_json(output,obj);return obj


def build_manifest_file_hashes(manifest_obj):
    """Canonical SHA-256 inventory of all manifest entries for live-receipt binding."""
    out={}
    for e in manifest_obj.get('entries',[]):out[f"futures:{e['symbol']}:{e['lane']}"]=e['sha256']
    for e in manifest_obj.get('spot_entries',[]):out[f"spot:{e['symbol']}:{e['lane']}"]=e['sha256']
    for k,e in (manifest_obj.get('snapshot_entries') or {}).items():out[f"snapshot:{k}"]=e['sha256']
    for e in manifest_obj.get('positioning_entries',[]):out[f"positioning:{e['symbol']}:{e['kind']}:{e.get('period') or ''}"]=e['sha256']
    for k,e in (manifest_obj.get('document_entries') or {}).items():out[f"document:{k}"]=e['sha256']
    return out


def write_live_receipt(receipt_path,run_id,cutoff_ms,acquisition_start_ms,acquisition_end_ms,manifest_path,manifest_obj,market_context_path=None,source='live_binance_public_rest'):
    if not isinstance(run_id,str) or not run_id.strip():raise ValueError('non-empty run_id required')
    core._integer(cutoff_ms,'cutoff_ms',0);core._integer(acquisition_start_ms,'acquisition_start_ms',1);core._integer(acquisition_end_ms,'acquisition_end_ms',1)
    if acquisition_end_ms<acquisition_start_ms:raise ValueError('invalid acquisition window')
    mp=Path(manifest_path).resolve()
    receipt={
        'schema':'c03-acquisition-receipt-v1',
        'mode':'live_closed',
        'archive_reconstruction':False,
        'source':source,
        'run_id':run_id,
        'cutoff_ms':cutoff_ms,
        'acquisition_start_ms':acquisition_start_ms,
        'acquisition_end_ms':acquisition_end_ms,
        'manifest_sha256':digest(mp),
        'market_context_sha256':digest(Path(market_context_path).resolve()) if market_context_path else None,
        'entries_sha256':build_manifest_file_hashes(manifest_obj),
        'created_ms':int(time.time()*1000),
    }
    write_json(receipt_path,receipt);return receipt


def verify_live_receipt(receipt_path,manifest_path,manifest_obj,expected_run_id=None,forbidden_parents=()):
    if not receipt_path:raise ValueError('live_closed requires trusted owner acquisition_receipt')
    rp=Path(receipt_path).resolve()
    for parent in forbidden_parents:
        par=Path(parent).resolve()
        if rp==par or par in rp.parents:raise ValueError('acquisition_receipt cannot reside in researcher-writable directory')
    if not rp.is_file():raise ValueError('acquisition_receipt missing')
    rec=json.loads(rp.read_text(encoding='utf-8'))
    if rec.get('schema')!='c03-acquisition-receipt-v1' or rec.get('mode')!='live_closed' or rec.get('archive_reconstruction') is not False:
        raise ValueError('invalid acquisition_receipt schema or mode')
    run_id=rec.get('run_id')
    if not isinstance(run_id,str) or not run_id.strip():raise ValueError('acquisition_receipt missing run_id')
    if manifest_obj.get('run_id')!=run_id:raise ValueError('manifest run_id mismatch against acquisition_receipt')
    if expected_run_id is not None and expected_run_id!=run_id:raise ValueError('config run_id mismatch against acquisition_receipt')
    if rec.get('cutoff_ms')!=manifest_obj.get('cutoff_ms'):raise ValueError('acquisition_receipt cutoff mismatch')
    if rec.get('manifest_sha256')!=digest(Path(manifest_path).resolve()):raise ValueError('manifest hash mismatch against acquisition_receipt')
    s_ms=rec.get('acquisition_start_ms');e_ms=rec.get('acquisition_end_ms')
    if type(s_ms) is not int or type(e_ms) is not int or s_ms<=0 or e_ms<s_ms:raise ValueError('invalid acquisition_receipt timestamps')
    if rec.get('entries_sha256')!=build_manifest_file_hashes(manifest_obj):raise ValueError('manifest entries hash mismatch against acquisition_receipt')
    return {
        'receipt_sha256':digest(rp),
        'run_id':run_id,
        'cutoff_ms':rec['cutoff_ms'],
        'acquisition_start_ms':s_ms,
        'acquisition_end_ms':e_ms,
        'market_context_sha256':rec.get('market_context_sha256'),
        'source':rec.get('source'),
    }


class Evidence:
    def __init__(self,manifest,receipt=None,expected_run_id=None,forbidden_receipt_parents=()):
        self.manifest_path=Path(manifest).resolve();self.obj=json.loads(self.manifest_path.read_text(encoding='utf-8'))
        self.manifest_sha=digest(self.manifest_path);self.cutoff=self.obj['cutoff_ms'];core._integer(self.cutoff,'cutoff_ms',0)
        self.mode=self.obj['mode'];self.symbols=self.obj['symbols'];self.metadata=self.obj.get('metadata',{})
        self.run_id=self.obj.get('run_id');self.receipt_verified=False;self.receipt_info=None
        if self.obj.get('schema')!='c03-evidence-v1' or self.mode not in ('archive_reconstruction','live_closed','strict_asof'):raise ValueError('manifest schema/mode')
        if not self.symbols or len(self.symbols)!=len(set(self.symbols)) or not all(valid_symbol(s) for s in self.symbols):raise ValueError('invalid manifest scope')
        if self.mode=='live_closed':
            self.receipt_info=verify_live_receipt(receipt,self.manifest_path,self.obj,expected_run_id=expected_run_id,forbidden_parents=forbidden_receipt_parents)
            self.receipt_verified=True
        self.root=Path(self.obj['history_root']).resolve();self.entries={};self.cache={};self.spot_entries={}
        if self.mode=='strict_asof' and any(self.obj.get(k) for k in ('c01_archive','spot_entries','snapshot_entries','positioning_entries','document_entries')):raise ValueError('archive auxiliary inputs require reconstruction; strict auxiliary staging not qualified')
        for e in self.obj.get('spot_entries',[]):
            key=(e['symbol'],e['lane'])
            if key in self.spot_entries or key[0] not in self.symbols or key[1] not in LANES:raise ValueError('invalid spot entry')
            if Path(e['file']).name!=f'spot_klines_{key[0]}_{key[1]}.csv':raise ValueError('invalid spot filename')
            self.spot_entries[key]=e
        for e in self.obj['entries']:
            key=(e['symbol'],e['lane'])
            if key in self.entries or key[0] not in self.symbols or key[1] not in LANES:raise ValueError('manifest entry outside unique scope')
            if e['file']!=f'klines_{key[0]}_{key[1]}.csv':raise ValueError('invalid file name')
            self.entries[key]=e
    def scope(self,symbols=None):
        if symbols is None or symbols=='ALL_AUTHORIZED' or symbols==['ALL_AUTHORIZED']:
            s=list(self.symbols)
        else:
            if isinstance(symbols,list) and 'ALL_AUTHORIZED' in symbols:
                raise ValueError('ALL_AUTHORIZED alias cannot be mixed with explicit symbols')
            s=symbols
        if not isinstance(s,list) or len(s)!=len(set(s)) or not set(s)<=set(self.symbols):raise ValueError('requested symbols outside authorized scope or duplicated')
        return s
    def get(self,symbol,lane,market='futures'):
        if symbol not in self.symbols or lane not in LANES or market not in ('futures','spot'):raise ValueError('outside scope')
        k=(market,symbol,lane)
        if k in self.cache:return self.cache[k]
        e=(self.entries if market=='futures' else self.spot_entries).get((symbol,lane))
        def result(status,reason,rows=None,**extra):return dict(status=status,reason=reason,rows=rows or [],**extra)
        if not e:r=result('unavailable','no manifest entry')
        elif self.mode=='strict_asof' and (type(e.get('available_ms'))!=int or e['available_ms']>self.cutoff):r=result('unavailable','availability not established by cutoff')
        else:
            p=(self.root/e['file']).resolve() if market=='futures' else Path(e['file']).resolve()
            try:
                if (market=='futures' and p.parent!=self.root) or not p.is_file() or digest(p)!=e['sha256']:raise ValueError('missing or revision hash mismatch')
                rows=core.closed_bars(core.load_klines_csv(p),self.cutoff)
                err=core._window_error(rows,core.IV_MS[lane]);expected=((self.cutoff+1)//core.IV_MS[lane])*core.IV_MS[lane]-1
                if err:r=result('invalid',err)
                elif not rows:r=result('insufficient','no closed bars')
                elif rows[-1]['ct']!=expected:r=result('insufficient','stale latest closed bar',last_close_ms=rows[-1]['ct'])
                else:r=result('evaluated',None,rows,sha256=e['sha256'],available_ms=e.get('available_ms'),last_close_ms=rows[-1]['ct'],first_open_ms=rows[0]['t'])
            except (OSError,ValueError,KeyError,TypeError,OverflowError) as exc:r=result('invalid',str(exc)[:300])
        self.cache[k]=r;return r
    def inventory(self,symbols=None,lanes=None):
        lanes=LANES if lanes is None else lanes
        if not lanes or any(l not in LANES for l in lanes):raise ValueError('invalid lane')
        rows=[]
        for s in self.scope(symbols):
            for lane in lanes:
                r=self.get(s,lane);rows.append(dict(symbol=s,lane=lane,bars=len(r['rows']),asset=self.metadata.get(s,{}),**{k:v for k,v in r.items() if k!='rows'}))
        return rows


class ResultStore:
    def __init__(self,root,on_put=None):
        self.root=Path(root).resolve();self.root.mkdir(parents=True,exist_ok=True)
        self._on_put=on_put
    def put(self,rows,provenance):
        handle=uuid.uuid4().hex
        coverage={s:sum(r.get('status')==s for r in rows) for s in STATUS}
        if sum(coverage.values())!=len(rows):raise ValueError('invalid terminal status')
        obj=dict(handle=handle,coverage=dict(requested=len(rows),**coverage),provenance=provenance,rows=rows)
        path=self.root/(handle+'.json')
        write_json(path,obj)
        if self._on_put is not None:
            self._on_put(handle,path,obj)
        return obj
    def load(self,handle):
        if not isinstance(handle,str) or len(handle)!=32 or any(c not in '0123456789abcdef' for c in handle):raise ValueError('invalid handle')
        p=self.root/(handle+'.json')
        if p.resolve().parent!=self.root:raise ValueError('invalid handle path')
        return json.loads(p.read_text(encoding='utf-8'))


def flatten(obj,prefix=''):
    out={}
    for k,v in obj.items():
        key=f'{prefix}.{k}' if prefix else str(k)
        if isinstance(v,dict) and v:out.update(flatten(v,key))
        else:out[key]=v
    return out


def render_markdown(rows,columns):
    def cell(v):
        if v is None:return '—'
        s=json.dumps(v,ensure_ascii=False,allow_nan=False,separators=(',',':')) if isinstance(v,(list,dict)) else (format(float(format(v,'.6g')),',.0f') if abs(v)>=1e6 else format(v,'.6g')) if isinstance(v,float) else str(v)
        return s.replace('\\','\\\\').replace('|','\\|').replace('\r',' ').replace('\n',' ')
    return '| '+' | '.join(cell(c) for c in columns)+' |\n| '+' | '.join('---' for _ in columns)+' |\n'+'\n'.join('| '+' | '.join(cell(r.get(c)) for c in columns)+' |' for r in rows)


def _project_cell(flat_row,col,prefix_map):
    if col in flat_row:return flat_row.get(col)
    sub=prefix_map.get(col)
    if not sub:return None
    out={k[len(col)+1:]:flat_row[k] for k in sub if k in flat_row}
    return out if out else None

def _normalize_sort_specs(sort,descending,names):
    if sort is None:return []
    if isinstance(sort,str):specs=[{'column':sort,'descending':bool(descending)}]
    elif isinstance(sort,dict):specs=[sort]
    elif isinstance(sort,list) and sort:specs=sort
    else:raise ValueError('sort must be a column name string, {column,direction}, or non-empty list thereof')
    out=[]
    for sp in specs:
        if isinstance(sp,str):col,desc=sp,bool(descending)
        elif isinstance(sp,dict):
            col=sp.get('column')
            if not isinstance(col,str):raise ValueError('sort item requires column string')
            if 'direction' in sp:
                d=str(sp['direction']).lower()
                if d not in ('asc','desc'):raise ValueError(f"invalid sort direction '{sp['direction']}'; expected 'asc' or 'desc'")
                desc=(d=='desc')
            elif 'descending' in sp:
                if type(sp['descending']) is not bool:raise ValueError('sort descending must be boolean')
                desc=sp['descending']
            else:desc=bool(descending)
        else:raise ValueError('sort item must be string or {column,direction} object')
        if col not in names:raise ValueError(f"unknown sort column '{col}'; available sample: {', '.join(names[:20])}")
        out.append((col,desc))
    return out

FILTER_OP_ALIASES={'==':'eq','!=':'ne','>':'gt','>=':'gte','<':'lt','<=':'lte'}
VALID_FILTER_OPS=frozenset({'eq','ne','in','gt','gte','lt','lte','is_null','not_null'})


def _normalize_filters(filters):
    """Normalize unambiguous filter forms while rejecting ambiguous/invalid specs."""
    if filters is None:return []
    if isinstance(filters,dict):
        out=[]
        for col,cond in filters.items():
            if not isinstance(col,str) or not col.strip():
                raise ValueError('filter column name must be a non-empty string')
            if isinstance(cond,dict):
                if not cond:raise ValueError(f"empty filter condition for '{col}'")
                if 'op' in cond and 'column' not in cond:
                    out.extend(_normalize_filters([{'column': col, **cond}]))
                    continue
                for raw_op,val in cond.items():
                    op=FILTER_OP_ALIASES.get(raw_op,raw_op)
                    if op not in VALID_FILTER_OPS:
                        raise ValueError(f"unknown filter operator '{raw_op}'; valid={sorted(VALID_FILTER_OPS)}. Example: [{{\"column\":\"values.rrp4_32\",\"op\":\"lte\",\"value\":25}}]")
                    item={'column':col,'op':op}
                    if op not in ('is_null','not_null'):item['value']=val
                    out.append(item)
            else:
                out.append({'column':col,'op':'eq','value':cond})
        return out
    if not isinstance(filters,list):
        raise ValueError('filters must be list of {column,op,value} objects (or unambiguous {column:value} dict). Example: [{"column":"values.rrp4_32","op":"lte","value":25}]')
    out=[]
    for f in filters:
        if not isinstance(f,dict) or 'column' not in f or 'op' not in f:
            raise ValueError('each filter requires {column, op, value?}. Example: [{"column":"symbol","op":"in","value":["BTCUSDT"]}]')
        raw_op=f['op']
        op=FILTER_OP_ALIASES.get(raw_op,raw_op)
        if op not in VALID_FILTER_OPS:
            raise ValueError(f"unknown filter operator '{raw_op}'; valid={sorted(VALID_FILTER_OPS)}")
        extra=set(f)-{'column','op','value','other_column'}
        if extra:
            raise ValueError(f"unexpected filter keys {sorted(extra)}; valid=['column','op','value','other_column']")
        nf=dict(f,op=op)
        out.append(nf)
    return out


def inspect_table(obj,columns=None,filters=None,sort=None,descending=False,offset=0,limit=20,format='json',distributions=None,symbols=None):
    core._integer(offset,'offset',0);core._integer(limit,'limit')
    if limit>250:raise ValueError('page size >250; use pagination')
    if format not in ('json','markdown','compact'):raise ValueError('unknown format')
    if symbols is not None:
        if not isinstance(symbols,list) or not symbols or any(not isinstance(s,str) or not s.strip() for s in symbols):
            raise ValueError('symbols must be a non-empty list of symbol strings')
    rows=[flatten(r) for r in obj['rows']];names=list(dict.fromkeys(k for r in rows for k in r))
    columns=columns or [k for k in ('symbol','lane','status','reason') if k in names]+[k for k in names if k not in ('symbol','lane','status','reason')][:8]
    prefix_map={}
    for c in columns:
        if c not in names:
            sub=[k for k in names if k.startswith(c+'.')]
            if sub:prefix_map[c]=sub
            else:
                hint=[k for k in names if c.split('.')[-1] in k][:8]
                msg=f"unknown column '{c}'; available sample: {', '.join(names[:15])}"
                if hint:msg+=f"; similar: {', '.join(hint)}"
                raise ValueError(msg)
    norm_filters=_normalize_filters(filters)
    if symbols is not None:
        if 'symbol' not in names:raise ValueError("table has no 'symbol' column for symbols filter")
        sym_set=set(symbols)
        for nf in norm_filters:
            if nf['column']=='symbol' and nf['op'] in ('eq','in'):
                raise ValueError("conflicting 'symbols' argument and explicit 'symbol' filter; use one")
        norm_filters=norm_filters+[{'column':'symbol','op':'in','value':sym_set}]
    def match(r,f):
        key=f['column'];op=f['op'];v=f.get('value');a=r.get(key)
        if key not in names:raise ValueError(f"unknown filter column '{key}'; available sample: {', '.join(names[:15])}")
        if 'other_column' in f:
            if 'value' in f or f['other_column'] not in names or op not in ('eq','ne','gt','gte','lt','lte'):raise ValueError('invalid column comparison')
            v=r.get(f['other_column'])
            if v is None:return False
        if op=='is_null':return a is None
        if op=='not_null':return a is not None
        if a is None:return False
        if op=='eq':return a==v
        if op=='ne':return a!=v
        if op=='in':
            if not isinstance(v,(list,tuple,set)):raise ValueError("filter op 'in' requires list value")
            return a in v
        if op not in ('gt','gte','lt','lte'):raise ValueError('unknown filter operator')
        if not core._finite(a) or not core._finite(v):return False
        return {'gt':a>v,'gte':a>=v,'lt':a<v,'lte':a<=v}[op]
    selected=[r for r in rows if all(match(r,f) for f in norm_filters)]
    order = _normalize_sort_specs(sort, descending, names)
    if len(order) == 1 and obj.get('provenance', {}).get('tool') == 'opportunity_discovery':
        column = order[0][0]
        if column.startswith('nominations.') and column.endswith('.rank'):
            comparison = column.removesuffix('.rank') + '.comparison_order'
            if comparison in names:
                order.append((comparison, False))
    for col,desc in reversed(order):
        present=[r for r in selected if r.get(col) is not None];missing=[r for r in selected if r.get(col) is None]
        if not all(core._finite(r[col]) for r in present) and not all(isinstance(r[col],str) for r in present):raise ValueError(f"sort column '{col}' requires scalar homogeneous values")
        selected=sorted(present,key=lambda r:r[col],reverse=desc)+missing
    page=[{c:_project_cell(r,c,prefix_map) for c in columns} for r in selected[offset:offset+limit]]
    d={}
    for c in distributions or []:
        if c not in names:raise ValueError(f"unknown distribution column '{c}'")
        bvals=[r[c] for r in selected if isinstance(r.get(c),bool)]
        if bvals and len(bvals)==sum(r.get(c) is not None for r in selected):
            tcnt=sum(1 for x in bvals if x)
            d[c]={'boolean_count':len(bvals),'true_count':tcnt,'false_count':len(bvals)-tcnt,'missing':len(selected)-len(bvals),'matching_denominator':len(selected)}
        else:
            vals=[r[c] for r in selected if core._finite(r.get(c))]
            d[c]={'numeric_count':len(vals),'missing_or_nonnumeric':len(selected)-len(vals),'quantiles':core.quantiles(vals) if vals else None}
    result=dict(handle=obj['handle'],coverage=obj['coverage'],matching_rows=len(selected),returned_rows=len(page),offset=offset,
                next_offset=offset+len(page) if offset+len(page)<len(selected) else None,available_columns=names,distributions=d)
    if format=='compact':
        result.update(columns=columns, rows=[[row.get(c) for c in columns] for row in page])
    else:
        result['markdown' if format=='markdown' else 'rows']=render_markdown(page,columns) if format=='markdown' else page
    return result

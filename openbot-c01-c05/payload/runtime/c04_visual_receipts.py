"""Host-generated chart lineage and numeric reconciliation, not proof of visual cognition.
The chart directory is host-owned. Agent supplies only digest and exact field bindings.
"""
import json
import math
import os
import re
from pathlib import Path
from c04_context import read_json,sha256
from c04_economics import number


def store_chart_receipt(chart_dir, result):
    root=Path(chart_dir).resolve()
    p=Path(result['path']).resolve()
    if p.parent!=root or not p.is_file() or sha256(p)!=result['sha256']:raise ValueError('chart output identity mismatch')
    receipt={k:result[k] for k in ('sha256','symbol','timeframe','bar_count','cutoff_ms','snapshot_sha256','source_run_id','source_last_close_ms')}
    receipt['filename']=p.name
    target=root/(result['sha256']+'.receipt.json')
    if target.is_symlink():raise ValueError('symlink receipt refused')
    if target.exists():
        old=read_json(target)
        if any(old.get(k)!=v for k,v in receipt.items() if k!='filename'):raise ValueError('chart receipt conflict')
        # identical pixels rendered again: retain existing verified receipt
        op=root/old['filename']
        if not op.is_file() or op.is_symlink() or sha256(op)!=result['sha256']:raise ValueError('prior chart receipt artifact missing or changed')
    else:
        with target.open('x',encoding='utf-8') as f:json.dump(receipt,f,allow_nan=False)
    return receipt


def verify_record(record, hs, *, chart_dir, snapshot, reader):
    """Verify chart bytes, source identity and exact numeric claims. Interpretation remains LLM-owned."""
    blockers=[]; sha=record['chart_sha256']
    if chart_dir is None or snapshot is None:return ['visual receipt: trusted chart directory/snapshot unavailable']
    root=Path(chart_dir).resolve(); rp=root/(sha+'.receipt.json')
    try:
        if rp.is_symlink():raise ValueError('symlink receipt')
        meta=read_json(rp); name=meta['filename']
        if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.png',name):raise ValueError('unsafe chart filename')
        p=root/name
        if p.is_symlink() or p.resolve().parent!=root or sha256(p)!=sha:raise ValueError('chart digest mismatch')
        if any(meta.get(k)!=v for k,v in {'sha256':sha,'symbol':record['symbol'],'timeframe':record['lane'],'source_run_id':snapshot.run_id,'snapshot_sha256':snapshot.digest,'cutoff_ms':snapshot.cutoff}.items()):raise ValueError('chart source identity mismatch')
        rows=snapshot.bars(record['symbol'],record['lane'],meta['bar_count'])
        if len(rows)!=meta['bar_count'] or rows[-1]['ct']!=meta['source_last_close_ms']:raise ValueError('chart window mismatch')
    except (ValueError,KeyError,OSError,TypeError) as e:return [f'visual receipt: {e}']
    if not record['material_change']:return []
    adj=record.get('adjudication') or {}; checks=adj.get('exact_checks')
    if not isinstance(checks,list) or not checks:return ['material visual change lacks structured exact_checks']
    for c in checks:
        try:
            if not isinstance(c,dict):raise ValueError('check must be object')
            expected=number(c['expected'],'visual expected value')
            if c.get('kind')=='artifact_field':
                if set(c)!={'kind','binding','expected'}:raise ValueError('artifact check fields mismatch')
                from c04_handover import _binding
                b=c['binding']; _binding(b,'visual exact check',record['symbol'],expected,hs,reader,blockers)
            elif c.get('kind')=='frozen_bar':
                if set(c)!={'kind','close_ms','field','expected'} or c['field'] not in ('o','h','l','c','v','qv','tb','tq','tc'):raise ValueError('frozen bar check fields mismatch')
                if type(c['close_ms']) is not int:raise ValueError('invalid bar timestamp')
                row=next((r for r in rows if r['ct']==c['close_ms']),None)
                if row is None:raise ValueError('bar not in chart window')
                if not math.isclose(number(row[c['field']],'frozen numeric value'),expected,rel_tol=1e-6,abs_tol=1e-8):raise ValueError('frozen value mismatch')
            else:raise ValueError('unsupported exact visual check')
        except (ValueError,KeyError,TypeError) as e:blockers.append(f'visual receipt: {e}')
    return blockers


def store_microstructure_receipt(chart_dir, sidecar):
    """Store an atomic lineage receipt for a WP13 microstructure PNG + JSON sidecar pair."""
    root = Path(chart_dir).resolve()
    p = Path(sidecar['path']).resolve()
    if p.parent != root or not p.is_file() or sha256(p) != sidecar['sha256']:
        raise ValueError('microstructure chart output identity mismatch')
    sidecar_path = Path(sidecar['sidecar_path']).resolve() if sidecar.get('sidecar_path') else None
    sidecar_sha = None
    if sidecar_path is not None:
        if sidecar_path.parent != root or not sidecar_path.is_file() or sidecar_path.is_symlink():
            raise ValueError('microstructure sidecar path mismatch')
        sidecar_sha = sha256(sidecar_path)
    receipt = {
        'schema': 'openbot-microstructure-receipt-v1',
        'sha256': sidecar['sha256'],
        'filename': p.name,
        'sidecar_filename': sidecar_path.name if sidecar_path is not None else None,
        'sidecar_sha256': sidecar_sha,
        'renderer_version': sidecar.get('renderer_version'),
        'symbol': sidecar['symbol'],
        'timeframe': sidecar.get('timeframe'),
        'cutoff_ms': sidecar.get('cutoff_ms'),
        'cache_key': sidecar.get('cache_key'),
        'historical_resting_l2_reconstructed': False,
        'execution_authorized': False,
    }
    target = root / f"{sidecar['sha256']}.microstructure.receipt.json"
    if target.is_symlink():
        raise ValueError('symlink receipt refused')
    if target.exists():
        old = read_json(target)
        if any(old.get(k) != v for k, v in receipt.items() if k not in ('filename', 'sidecar_filename', 'sidecar_sha256')):
            raise ValueError('microstructure receipt conflict')
        return old
    tmp = root / f".{sidecar['sha256']}.{os.getpid()}.tmp"
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(receipt, f, indent=2, sort_keys=True, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise
    return receipt



def verified_neutral_sidecar(chart_dir, record):
    """Resolve a host-rendered chart and, when present, its verified neutral JSON."""
    root = Path(chart_dir).resolve()
    p = Path(record['path'])
    key = record.get('sha256')
    if p.is_symlink() or p.resolve().parent != root or not p.is_file():
        raise ValueError('chart path outside bound chart directory or missing')
    if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{64}', key) or sha256(p) != key:
        raise ValueError('chart digest mismatch')
    receipt = root / f'{key}.microstructure.receipt.json'
    legacy_receipt = root / f'{key}.receipt.json'
    if legacy_receipt.is_symlink() or not legacy_receipt.is_file():
        raise ValueError('host chart receipt missing')
    if not receipt.exists():
        if p.with_suffix('.json').exists() or record.get('sidecar_path'):
            raise ValueError('unverified chart sidecar')
        return record
    if receipt.is_symlink():
        raise ValueError('symlink chart receipt')
    meta = read_json(receipt)
    filename = meta.get('filename')
    sidecar_name = meta.get('sidecar_filename')
    if (not isinstance(filename, str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.png', filename)
            or sidecar_name != Path(filename).with_suffix('.json').name):
        raise ValueError('invalid chart sidecar receipt')
    p = root / filename
    sidecar = root / sidecar_name
    if p.is_symlink() or not p.is_file() or sidecar.is_symlink() or not sidecar.is_file():
        raise ValueError('receipted chart pair missing')
    if meta.get('sha256') != key or sha256(p) != key or sha256(sidecar) != meta.get('sidecar_sha256'):
        raise ValueError('chart sidecar digest mismatch')
    sc = read_json(sidecar)
    if (sc.get('thesis_free') is not True
            or (sc.get('capabilities_rendered') or {}).get('scenario_geometry')
            or (sc.get('exact_values') or {}).get('scenario_geometry') is not None):
        raise ValueError('scenario-bearing chart cannot enter blind review')
    return {**sc, 'path': str(p), 'sidecar_path': str(sidecar),
            'sidecar_sha256': meta['sidecar_sha256']}

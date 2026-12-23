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

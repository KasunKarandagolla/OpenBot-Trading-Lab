"""Portable C04 offline CLI. No network, model invocation, credentials or state writes.
Host supplies trusted input paths; do not expose arbitrary path arguments as LLM tools.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from c04_context import prepare,candidate,report,read_json,EvidenceReader,sha256
from c04_handover import validate_draft,render_report
from c04_economics import geometry,carry_sensitivity,reference_friction,adjusted_geometry
from c04_conditions import evaluate_lifecycle
from c04_diagnostics import count_claim,watermark_relation
from c04_frozen import FrozenSnapshot


def dump(obj): return json.dumps(obj,indent=2,ensure_ascii=False,allow_nan=False)+'\n'


def write_bundle(dest, obj, receipt):
    """Stage immutable *offline draft* directory with receipt last. Not state publication.
    Existing destination never overwritten by normal single-writer use. Host must bind
    outputs to its authoritative revision/lock for production publication.
    """
    dest=Path(dest).absolute()
    if dest.exists() or dest.is_symlink():raise FileExistsError(dest)
    dest.parent.mkdir(parents=True,exist_ok=True)
    # Serialize cooperating offline writers with short Windows-safe names; never remove another writer's lock.
    short_id=hashlib.sha256(dest.name.encode('utf-8')).hexdigest()[:8]
    lock=dest.parent/f'.l-{short_id}.lk'
    fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    tmp=None
    try:
        if dest.exists() or dest.is_symlink():raise FileExistsError(dest)
        tmp=Path(tempfile.mkdtemp(prefix='.t-',dir=dest.parent))
        files={'c04_handover.draft.json':dump(obj),'C04_OPPORTUNITIES.draft.md':render_report(obj,receipt),'validation_receipt.json':dump(receipt)}
        for name,body in files.items():
            with (tmp/name).open('w',encoding='utf-8',newline='\n') as f:
                f.write(body);f.flush();os.fsync(f.fileno())
        manifest={'status':'offline_draft_only','production_routable':False,'files':{n:sha256(tmp/n) for n in files}}
        (tmp/'bundle_receipt.json').write_text(dump(manifest),encoding='utf-8')
        if dest.exists() or dest.is_symlink():raise FileExistsError(dest)
        tmp.rename(dest)
        return manifest
    finally:
        if tmp is not None and tmp.exists():shutil.rmtree(tmp)
        os.close(fd);lock.unlink(missing_ok=True)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest='command',required=True)
    def case_args(q):
        q.add_argument('--case',required=True,type=Path);q.add_argument('--expected-run-id');q.add_argument('--expected-cutoff-ms',type=int);q.add_argument('--expected-handover-sha256')
        q.add_argument('--registry',type=Path,help='owner-supplied registry JSON (or state with evidence_registry)');q.add_argument('--runs-root',type=Path);q.add_argument('--decision-ms',type=int)
    q=sub.add_parser('prepare');case_args(q)
    q=sub.add_parser('candidate');q.add_argument('--case',required=True,type=Path);q.add_argument('--id',required=True)
    q=sub.add_parser('report');q.add_argument('--case',required=True,type=Path);q.add_argument('--name',required=True)
    for cmd in ('validate','bundle'):
        q=sub.add_parser(cmd);case_args(q);q.add_argument('--draft',required=True,type=Path)
        if cmd=='bundle':q.add_argument('--output',required=True,type=Path)
    q=sub.add_parser('artifact');case_args(q);q.add_argument('--handle',required=True)
    for cmd in ('geometry','carry','friction','adjusted','conditions','count-claim','watermark'):
        q=sub.add_parser(cmd);q.add_argument('--input',required=True,type=Path)
    for cmd in ('frozen-bars','frozen-measures','frozen-chart'):
        q=sub.add_parser(cmd);q.add_argument('--run-dir',type=Path,required=True);q.add_argument('--run-id',required=True);q.add_argument('--cutoff-ms',type=int,required=True);q.add_argument('--snapshot-sha256');q.add_argument('--symbol',required=True);q.add_argument('--lane',required=True);q.add_argument('--bars',type=int,default=96)
        if cmd=='frozen-chart':q.add_argument('--output',type=Path,required=True)
    a=p.parse_args(argv)
    if a.command.startswith('frozen-'):
        with FrozenSnapshot(a.run_dir,expected_run_id=a.run_id,expected_cutoff_ms=a.cutoff_ms,expected_sha256=a.snapshot_sha256) as snap:
            if a.command=='frozen-bars':res={'run_id':snap.run_id,'cutoff_ms':snap.cutoff,'snapshot_sha256':snap.digest,'symbol':a.symbol,'lane':a.lane,'rows':snap.bars(a.symbol,a.lane,a.bars)}
            elif a.command=='frozen-measures':res=snap.measures(a.symbol,a.lane,a.bars)
            else:res=snap.chart(a.symbol,a.lane,a.output,a.bars)
        print(dump(res),end='');return
    if a.command=='candidate':print(dump(candidate(a.case,a.id)),end='');return
    if a.command=='report':print(report(a.case,a.name));return
    funcs={'geometry':geometry,'carry':carry_sensitivity,'friction':reference_friction,'adjusted':adjusted_geometry,'conditions':evaluate_lifecycle,'count-claim':count_claim,'watermark':watermark_relation}
    if a.command in funcs:print(dump(funcs[a.command](**read_json(a.input))),end='');return
    obj=read_json(a.draft) if a.command in ('validate','bundle') else None
    reader=None
    if a.registry is not None or a.runs_root is not None:
        if a.registry is None or a.runs_root is None: p.error('registry and runs-root must be supplied together')
        decision=obj['decision_ms'] if obj else a.decision_ms
        if type(decision) is not int: p.error('explicit decision-ms required with registry')
        reg=read_json(a.registry);reader=EvidenceReader(reg.get('evidence_registry',reg),a.runs_root,decision)
    if a.command=='artifact':
        if reader is None:p.error('artifact requires trusted registry and runs-root')
        print(dump(reader.artifact(a.handle)),end='');return
    context=prepare(a.case,reader=reader,expected_run_id=a.expected_run_id,expected_cutoff_ms=a.expected_cutoff_ms,expected_handover_sha256=a.expected_handover_sha256)
    if a.command=='prepare':print(dump(context),end='');return
    receipt=validate_draft(obj,context,reader=reader)
    if a.command=='bundle':print(dump(write_bundle(a.output,obj,receipt)),end='')
    else:print(dump(receipt),end='')


if __name__=='__main__':main()

"""Provider-neutral lifecycle for the permanently installed C01-C03 researcher.
Only the selected OpenBot agent supplies reasoning; this module performs mechanical
acquisition/staging/publication checks. No provider inference or account endpoints.
"""
import argparse
import hashlib
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

import c01_routine
import c01_routine_v2
import c03_acquisition as acq
import comp01_core as core
from c03_evidence import Evidence, LANES, digest, write_json
from c03_retained import prepare_c01_live
from c03_research import Research, BASIS_READ_ONLY
from basis_specialist import policy as basis_policy
import handover as ho
import intelligence_state as ist
import market_cache as mc
from active_research_lock import acquire_lease, verify_lease, renew_lease, release_lease, inspect_lease

VERSION='1.4.0-rc7-dev14-c2.2-g2-r1'  # Runtime version
RELEASE_ID='1.4.0-rc7-dev14-c2.2-g2-r1'  # Upgraded C01-C05 Architecture D release identity
_ROOT_DIR=Path(__file__).resolve().parents[1]
# Immutable install nests runtime under <root>/releases/<version>; legacy layouts differ.
_SETTINGS_ROOT=_ROOT_DIR.parent.parent if _ROOT_DIR.parent.name=='releases' else _ROOT_DIR
DEFAULT_SETTINGS=_SETTINGS_ROOT/'settings.1.4.0-rc7-dev14-c2.2-g2-r1.json'
RUN_RE=re.compile(r'^research-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}$')

def now_ms():return int(time.time()*1000)
def read(path):return json.loads(Path(path).read_text(encoding='utf-8-sig'))
def state_path(run):return run/'owner'/'state.json'
def config_path(run,phase):return run/'owner'/('c01_config.json' if phase=='c01' else 'c03_config.json')
def update(run,**fields):
    p=state_path(run);s=read(p) if p.is_file() else {};s.update(fields,updated_ms=now_ms());write_json(p,s);return s

def _use_v2_cache(s):
    """Honor use_market_cache_v2 (defaulted to True by settings(path) on upgraded JSON configs)."""
    return bool(s.get('use_market_cache_v2'))


def settings(path):
    s=read(path)
    if s.get('schema')!='openbot-research-settings-v1':raise ValueError('settings schema')
    if 'execution_authorized' in s and s.get('execution_authorized') is not False:
        raise ValueError('hard lock violation: execution_authorized must be strictly false')
    if 'use_market_cache_v2' not in s:
        s['use_market_cache_v2']=True
    elif type(s['use_market_cache_v2']) is not bool:
        raise ValueError('explicit boolean settings: use_market_cache_v2')
    root=Path(s['runs_dir'])
    if not root.is_absolute():raise ValueError('runs_dir must be absolute')
    for k in ('public_network_authorized','basis_enabled','basis_routine_breadth','reuse_prior_histories'):
        if type(s.get(k)) is not bool:raise ValueError('explicit boolean settings: '+k)
    for k in ('run_max_attempts','routine_max_attempts','weight_cap','top_n','workers'):
        core._integer(s[k],k)
    if 'structural_index_enabled' in s and type(s['structural_index_enabled']) is not bool:raise ValueError('explicit boolean structural_index_enabled')
    if 'c01_c02_v131_enabled' in s and type(s['c01_c02_v131_enabled']) is not bool:raise ValueError('explicit boolean c01_c02_v131_enabled')
    if 'comparative_discovery_required' in s and type(s['comparative_discovery_required']) is not bool:raise ValueError('explicit boolean comparative_discovery_required')
    if 'comparative_discovery_bypass_reason' in s:
        reason=s['comparative_discovery_bypass_reason']
        if not isinstance(reason,str) or not reason.strip() or len(reason)>400:raise ValueError('comparative discovery bypass requires a bounded reason')
    if s['routine_max_attempts']>s['run_max_attempts']:raise ValueError('stage cap exceeds run cap')
    if 'collector_enabled' in s and type(s['collector_enabled']) is not bool:raise ValueError('explicit boolean collector_enabled')
    if 'collector_cache_max_mib' in s and (type(s['collector_cache_max_mib']) is not int or not 64<=s['collector_cache_max_mib']<=32768):raise ValueError('collector cache ceiling')
    if s.get('basis_enabled'):s['basis_policy']=basis_policy(s)
    if s['weight_cap']>acq.DEFAULT_DOMAIN_CAPS['binance_fapi_weight']:raise ValueError('weight cap above reviewed safety default')
    if set(s['depths'])!=set(LANES):raise ValueError('explicit routine depths for all lanes')
    for d in s['depths'].values():core._integer(d,'depth')
    if not set(s.get('basis_qualified_tools',[]))<=BASIS_READ_ONLY:raise ValueError('unapproved specialist tool')
    if s['basis_routine_breadth'] and not s['basis_enabled']:raise ValueError('Basis routine access requires owner enablement')
    return s

def run_dir(s,run_id):
    if not RUN_RE.fullmatch(run_id):raise ValueError('invalid run id')
    root=Path(s['runs_dir']).resolve();run=(root/run_id).resolve()
    if run.parent!=root or not state_path(run).is_file():raise ValueError('unknown run')
    if read(state_path(run)).get('run_id')!=run_id:raise ValueError('run identity mismatch')
    return run

def validate_report_files(root,report,history_only=False):
    hashes=report.get('file_sha256') or {}
    if not hashes:raise ValueError('acquisition file hashes absent')
    checked=0
    for rel,sha in hashes.items():
        if history_only and not (rel.startswith('klines/') and rel.endswith('.csv')):continue
        p=(root/rel).resolve()
        if root not in p.parents or not p.is_file() or digest(p)!=sha:raise ValueError('acquisition file mismatch: '+rel)
        checked+=1
    if not checked:raise ValueError('no verified acquisition files')
    return checked

def prior_run(s):
    """Use only a successfully published prior run, not scratch/evaluation data."""
    root=Path(s['runs_dir']).resolve()
    for p in sorted(root.glob('research-*/owner/state.json'),reverse=True):
        try:
            st=read(p);run=p.parents[1]
            if st.get('status') not in ('published','published_partial') or st['run_id']!=run.name:continue
            cfg=read(config_path(run,'c03'));ctx=Path(cfg['market_context'])
            if not ctx.is_file() or digest(ctx)!=cfg['market_context_sha256']:continue
            info={'run_id':run.name,'market_context':str(ctx),'market_context_sha256':cfg['market_context_sha256'],'cutoff_ms':st['cutoff_ms']}
            if s['reuse_prior_histories']:
                ev=run/'c01_evidence';rep=read(ev/'acquisition_report.json')
                if digest(ev/'acquisition_report.json')!=st.get('acquisition_report_sha256') or rep['run_id']!=run.name or rep['cutoff_ms']!=st['cutoff_ms'] or rep['klines_status']!='ok':continue
                # Validate original history bytes and recorded cutoff before incremental merge.
                validate_report_files(ev.resolve(),rep,history_only=True)
                info.update(history_dir=str(ev/'klines'),prior_cutoff_ms=rep['cutoff_ms'])
            return info
        except (OSError,ValueError,KeyError,TypeError):continue
    return None

def qualified_worker(s):
    qpath=s.get('worker_qualification_file')
    if not qpath:
        return dict(
            isolated_worker_qualified=False,
            novel_python_enabled=False,
            novel_python_required=False,
            deterministic_tools_sufficient=True,
            worker_status='not_qualified',
            reason='worker_qualification_file not configured; deterministic C01-C04 batch tools cover standard research without unrestricted code execution',
        )
    try:
        q=read(qpath);image=q.get('image_id');checks=q.get('container_checks',{})
        if (q.get('status')!='qualification_checks_passed' or not isinstance(image,str) or not re.fullmatch(r'sha256:[a-f0-9]{64}',image)
            or not all(checks.get(k) is True for k in ('uid_nonroot','readonly_app','host_mount_paths_absent'))
            or checks.get('interfaces')!=['lo'] or q.get('safe_computation') is not True or q.get('timeout') is not True or q.get('blocked_operations')!=3):
            raise ValueError('worker qualification record invalid')
        if not shutil.which('docker'):raise ValueError('Docker executable unavailable')
        proc=subprocess.run(['docker','image','inspect',image],timeout=10,capture_output=True,text=True,check=False)
        if proc.returncode!=0:
            raw_err=(proc.stderr or proc.stdout or '').splitlines()[0] if (proc.stderr or proc.stdout) else ''
            safe_err=re.sub(r'([A-Za-z]:\\[^\s]+|/[^\s]+|(?:token|key|secret|password|auth)[^\s,;]*)','[redacted]',raw_err,flags=re.I).strip()[:160]
            raise ValueError(f'docker image inspect failed (rc={proc.returncode}): {safe_err}' if safe_err else f'docker image inspect failed (rc={proc.returncode})')
        image_info=json.loads(proc.stdout)[0]
        if image_info.get('Id')!=image or image_info.get('Config',{}).get('Volumes'):raise ValueError('qualified image identity or mounts changed')
        return dict(isolated_worker_qualified=True,isolated_image_id=image,worker_status='qualified_image_present')
    except (OSError,ValueError,KeyError,TypeError,IndexError,subprocess.SubprocessError) as exc:
        return dict(isolated_worker_qualified=False,worker_status='unavailable: '+type(exc).__name__)

def _state_dir(s):
    if s.get('state_dir'):
        p=Path(s['state_dir'])
        if not p.is_absolute():raise ValueError('state_dir must be absolute')
        return p.resolve()
    return (Path(s['runs_dir']).resolve().parent/'state')

def start(s,authorized=False,*,scope=None,target_symbols=None,request_text='Perform fresh market research.',lock_mode=None,controlling_pid=None,owner_override=False,override_reason=None,min_fencing_generation=None,dynamic_candidate_id=None):
    if not authorized or not s['public_network_authorized']:raise PermissionError('owner public read-only authorization required')
    eff_lock_mode=lock_mode or s.get('research_lock_mode','production')
    if dynamic_candidate_id is not None:
        if not _use_v2_cache(s) or eff_lock_mode!='production' or owner_override or scope not in (None,'targeted') or target_symbols:
            raise ValueError('dynamic focus requires the normal fenced cache path and supplies its own target')
    st_lock_dir=_state_dir(s)
    run_id='research-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    lease=acquire_lease(
        st_lock_dir,
        owner=s.get('lock_owner','market_researcher'),
        run_id=run_id,
        phase='c01_acquiring',
        controlling_pid=controlling_pid,
        ttl_ms=int(s.get('research_lock_ttl_ms',45*60*1000)),
        mode=eff_lock_mode,
        owner_override=owner_override,
        override_reason=override_reason,
        min_fencing_generation=min_fencing_generation,
    )
    candidate=None
    try:
        if dynamic_candidate_id is not None:
            from dynamic_discovery import claim
            if lease is None:raise ValueError('dynamic focus requires an active research lease')
            candidate=claim(st_lock_dir,dynamic_candidate_id,run_id=run_id,now_ms=now_ms())
            scope,target_symbols='targeted',[candidate['symbol']]
        focus = {'dynamic_candidate':candidate} if candidate is not None else {}
        res=_start_locked(s,run_id=run_id,scope=scope,target_symbols=target_symbols,request_text=request_text,lease=lease,**focus)
        if lease is not None:
            renew_lease(st_lock_dir,lease_token=lease['lease_token'],fencing_generation=lease['fencing_generation'],run_id=run_id,phase='c01_ready')
            res['lease_token']=lease['lease_token']
            res['fencing_generation']=lease['fencing_generation']
        return res
    except BaseException:
        if lease is not None:
            release_lease(st_lock_dir,lease_token=lease['lease_token'],fencing_generation=lease['fencing_generation'],run_id=run_id,reason='start_failed')
        if candidate is not None:
            _resolve_dynamic_candidate(s,{'dynamic_candidate':candidate,'run_id':run_id},'pending_investigation')
        raise


def prior_c02_carryover(s, *, before_cutoff_ms):
    """Select latest intact sealed anticipation strictly before the new cutoff."""
    from c01_c02_context import validate_c02_anticipation
    root=Path(s['runs_dir']).resolve()
    candidates=[]
    for p in root.glob('research-*/owner/state.json'):
        try:
            st=read(p);run=p.parents[1]
            if st.get('run_id')!=run.name or st.get('status') not in ('published','published_partial','published_degraded'):continue
            cut=st.get('cutoff_ms')
            if type(cut) is not int or cut>=before_cutoff_ms:continue
            cfg=read(config_path(run,'c03'));ant=run/'owner'/'C02_ANTICIPATION.json'
            if Path(cfg.get('c02_anticipation','')).resolve()!=ant.resolve() or ant.is_symlink() or digest(ant)!=cfg.get('c02_anticipation_sha256'):continue
            ctx=run/'owner'/'c01_v131_context.json'
            if digest(ctx)!=cfg.get('c01_v131_context_sha256'):continue
            val=validate_c02_anticipation(read(ant),source_run_id=run.name,cutoff_ms=cut,context_sha256=digest(ctx),context=read(ctx))
            if not val['valid']:continue
            candidates.append({'run_id':run.name,'status':st['status'],'cutoff_ms':cut,'c02_anticipation':str(ant),'c02_anticipation_sha256':digest(ant)})
        except (OSError,ValueError,KeyError,TypeError):continue
    return max(candidates,key=lambda r:(r['cutoff_ms'],r['run_id'])) if candidates else None

def prior_reference_membership(s,*,before_cutoff_ms):
    """Latest intact non-targeted published cohort, independent of C02 lineage."""
    candidates=[]
    for p in Path(s['runs_dir']).resolve().glob('research-*/owner/state.json'):
        try:
            st=read(p);run=p.parents[1];cut=st.get('cutoff_ms')
            if st.get('run_id')!=run.name or st.get('status') not in ('published','published_partial','published_degraded') or type(cut) is not int or cut>=before_cutoff_ms:continue
            cfg=read(config_path(run,'c03'));m=p.parent/'c01_reference_membership.json'
            if cfg.get('sync_scope') not in ('complete','partial','legacy_acquisition') or m.is_symlink() or digest(m)!=cfg.get('c01_reference_membership_sha256'):continue
            data=read(m)
            if data.get('source_run_id')!=run.name or data.get('cutoff_ms')!=cut or not isinstance(data.get('symbols'),list) or not all(isinstance(x,str) for x in data['symbols']):continue
            candidates.append((cut,run.name,set(data['symbols'])))
        except (OSError,ValueError,KeyError,TypeError):continue
    return max(candidates,key=lambda x:x[:2])[2] if candidates else None


def _start_locked(s,*,run_id,scope=None,target_symbols=None,request_text='Perform fresh market research.',lease=None,dynamic_candidate=None):
    worker=qualified_worker(s)
    root=Path(s['runs_dir']).resolve();root.mkdir(parents=True,exist_ok=True)
    prior=prior_run(s)
    run=root/run_id;run.mkdir();owner=run/'owner';owner.mkdir();research=run/'research';research.mkdir();(research/'external').mkdir();out=research/'c03_out';out.mkdir();ev=run/'c01_evidence';ledger=owner/'acquisition_ledger.json'
    use_v2=_use_v2_cache(s)
    prior_state_rev=0
    update(run,schema='openbot-research-run-v2' if use_v2 else 'openbot-research-run-v1',release=RELEASE_ID,runtime_version=VERSION,run_id=run_id,status='acquiring',started_ms=now_ms(),prior=prior,requested_scope=scope,target_symbols=target_symbols,lease_token=(lease or {}).get('lease_token'),fencing_generation=(lease or {}).get('fencing_generation'))
    if dynamic_candidate is not None:
        update(run,dynamic_candidate=dynamic_candidate)
    try:
        caps={}  # Authenticated Basis uses its own persistent daily ledger, not native run limits.
        extra_cfg={}
        if use_v2:
            st_dir=_state_dir(s);st_dir.mkdir(parents=True,exist_ok=True)
            cache_path=st_dir/'market_cache_v2.sqlite'
            ist_path=st_dir/'intelligence_state.json'
            prior_state=ist.load_intelligence_state(ist_path)
            prior_state_rev=prior_state['revision'] if isinstance(prior_state,dict) and type(prior_state.get('revision')) is int else 0
            prior_pf=None
            if prior:
                pf_prev=Path(s['runs_dir']).resolve()/prior['run_id']/'owner'/'preflight_attention.json'
                if pf_prev.is_file():prior_pf=read(pf_prev)
            rep=c01_routine_v2.run_c01_routine_v2(
                ev,run_id,ledger,cache_path,
                prior_state=prior_state,prior_preflight=prior_pf,request_text=request_text,
                explicit_scope=scope,target_symbols=target_symbols,
                max_attempts=s.get('routine_sync_max_attempts',s['routine_max_attempts']),
                cold_max_attempts=s.get('cold_sync_max_attempts',s['run_max_attempts']),
                weight_cap=s['weight_cap'],top_n=s['top_n'],workers=s['workers'],
                retention_depths=s.get('retention_depths'),analytical_depths=s.get('analytical_depths'),
                run_max_attempts=s['run_max_attempts'],domain_caps=caps,
            )
            # Dependency invalidation on cache overlap revision / native repair (persisted even if this run fails later!)
            repaired_syms=(rep.get('cache_sync_summary') or {}).get('repaired_symbols') or []
            if prior_state and repaired_syms:
                flagged,inv_rep=ist.invalidate_symbols_after_repair(prior_state,repaired_syms,'cache_overlap_or_native_repair',at_ms=now_ms())
                if inv_rep['affected_hypotheses'] or inv_rep['affected_handles'] or inv_rep.get('affected_c04_opportunities'):
                    flagged['revision']=prior_state_rev+1
                    prior_state=ist.publish_intelligence_state(ist_path,flagged,expected_revision=prior_state_rev,runs_root=Path(s['runs_dir']).resolve(),require_disk_verification=False,repaired_symbols=repaired_syms,lease_token=lease.get('lease_token'),fencing_generation=lease.get('fencing_generation'),run_id=run_id)
                    prior_state_rev=prior_state['revision']
                    write_json(owner/'cache_repair_invalidation.json',inv_rep)
            # Freeze read-only snapshot of prior intelligence for bounded tool access
            if prior_state is not None:
                write_json(owner/'prior_intelligence_snapshot.json',prior_state)
            if (ev/'analysis'/'preflight_attention.json').is_file():
                shutil.copyfile(ev/'analysis'/'preflight_attention.json',owner/'preflight_attention.json')
            extra_cfg={
                'specialist_segments_db':str(st_dir/'specialist_segments.sqlite'),
                'prior_intelligence_file':str(owner/'prior_intelligence_snapshot.json') if (owner/'prior_intelligence_snapshot.json').is_file() else None,
                'preflight_file':str(owner/'preflight_attention.json') if (owner/'preflight_attention.json').is_file() else None,
                'bench_1d_dir':str(ev/'klines_1d') if (ev/'klines_1d').is_dir() else None,
            }
            validate_report_files(ev.resolve(),rep)
            man=owner/'manifest.json';receipt=owner/'acquisition_receipt.json'
            prepare_c01_live(ev,man,'universe',run_id,ev/'acquisition_report.json',receipt,forbidden_parents=(research,))
            # For targeted sync, restrict Research manifest symbols to active target scope (keeps honest denominators)
            if rep.get('sync_scope')=='targeted' and rep.get('active_symbols'):
                mobj=read(man);active=set(rep['active_symbols'])
                mobj['symbols']=sorted(active)
                mobj['entries']=[e for e in mobj['entries'] if e['symbol'] in active]
                mobj['spot_entries']=[e for e in mobj.get('spot_entries',[]) if e['symbol'] in active]
                mobj['positioning_entries']=[e for e in mobj.get('positioning_entries',[]) if e['symbol'] in active]
                mobj['c01_archive']['scope_kind']='targeted'
                write_json(man,mobj)
                from c03_evidence import write_live_receipt
                write_live_receipt(receipt,run_id,rep['cutoff_ms'],rep['acquisition_start_ms'],rep['acquisition_end_ms'],man,mobj,source='live_binance_public_rest')
        else:
            rep=c01_routine.run_c01_routine(ev,run_id,ledger,max_attempts=s['routine_max_attempts'],weight_cap=s['weight_cap'],top_n=s['top_n'],depths=s['depths'],workers=s['workers'],prior_history_dir=prior.get('history_dir') if prior else None,prior_cutoff_ms=prior.get('prior_cutoff_ms') if prior else None,enable_basis=False,basis_max_requests=8,run_max_attempts=s['run_max_attempts'],domain_caps=caps)
            validate_report_files(ev.resolve(),rep)
            man=owner/'manifest.json';receipt=owner/'acquisition_receipt.json'
            prepare_c01_live(ev,man,'universe',run_id,ev/'acquisition_report.json',receipt,forbidden_parents=(research,))
        if s.get('collector_enabled') is True:
            from collector_evidence import bind,cache_path
            if s.get('collector_v4_path'):
                cp=Path(s['collector_v4_path']).resolve()
            elif s.get('collector_cache_path'):
                cp=Path(s['collector_cache_path']).resolve()
            else:
                cp=cache_path(_state_dir(s))
            binding=bind(cp)
            extra_cfg.update(
                collector_enabled=True,
                collector_v4_path=(str(cp) if binding.get('status')=='v4_bound_readonly' else None),
                collector_cache_path=str(cp),
                collector_binding=binding,
            )
        # Explicit owner activation preserves legacy replay without making the new contract model-optional.
        enabled=s.get('c01_c02_v131_enabled',False)
        c01_v131_path=None;c02_digest_sanitized_path=None;prior_c02=None
        if enabled:
            from c01_c02_context import build_c01_v131_context_bundle
            prior_c02=prior_c02_carryover(s,before_cutoff_ms=rep['cutoff_ms'])
            # Canonical Evidence rejects incorrect receipts, stale bars and digest mismatches.
            # Data insufficiency is returned as coverage/status, never swallowed as success.
            old_cohort=prior_reference_membership(s,before_cutoff_ms=rep['cutoff_ms'])
            struct_enabled=bool(s.get('structural_index_enabled', True))
            v131=build_c01_v131_context_bundle(ev,man,cutoff_ms=rep['cutoff_ms'],receipt=receipt,
                expected_run_id=run_id,prior_cohort_symbols=old_cohort,min_turnover_usdt=s.get('c01_reference_turnover_usdt',20_000_000),sync_scope=rep.get('sync_scope') or scope or 'legacy_acquisition',structural_index_enabled=struct_enabled)
            extra_cfg['structural_index_enabled'] = struct_enabled
            if struct_enabled and isinstance(v131.get('structural_index'), dict):
                si_p = owner / 'c01_structural_index.json'
                write_json(si_p, v131['structural_index'], compact=True)
                extra_cfg['structural_index_path'] = str(si_p)
                extra_cfg['structural_index_sha256'] = digest(si_p)
            if extra_cfg.get('collector_v4_path'):
                from collector_evidence import query as query_collector
                from opportunity_discovery import collector_window_facts
                cutoff = rep['cutoff_ms']
                end = ((cutoff + 1) // (15 * 60_000)) * (15 * 60_000)
                qualified = {symbol: {} for symbol in ('BTCUSDT','ETHUSDT')}
                if end >= 3_600_000:
                    for lane in ('flow','profile'):
                        for card in query_collector(str(cp), binding, list(qualified), lane, end - 3_600_000, end, cutoff):
                            qualified[card['symbol']][lane] = collector_window_facts(
                                card,mode='live_closed',observation_cutoff_ms=cutoff,decision_ms=now_ms())
                v131['context_bundle']['benchmark_collector'] = qualified
            c01_v131_path=owner/'c01_v131_context.json';write_json(c01_v131_path,v131['context_bundle'])
            membership=owner/'c01_reference_membership.json';write_json(membership,{'source_run_id':run_id,'cutoff_ms':rep['cutoff_ms'],'symbols':v131['reference_cohort_symbols']})
            extra_cfg.update(c01_c02_v131_enabled=True,c01_v131_context=str(c01_v131_path),c01_v131_context_sha256=digest(c01_v131_path),c01_v131_context_available_ms=now_ms(),
                             c01_reference_membership=str(membership),c01_reference_membership_sha256=digest(membership),prior_c02_carryover=prior_c02,sync_scope=rep.get('sync_scope') or scope or 'legacy_acquisition')
            if v131['sanitized_digest'] is not None:
                c02_digest_sanitized_path=owner/'c02_digest_sanitized.json';write_json(c02_digest_sanitized_path,v131['sanitized_digest'])
                extra_cfg.update(c02_digest_sanitized=str(c02_digest_sanitized_path),c02_digest_sanitized_sha256=digest(c02_digest_sanitized_path),c02_digest_sanitized_available_ms=now_ms())
        # Basis is permanently retired from active runtime dependencies regardless of legacy settings.
        from c01_c02_context import comparative_discovery_policy
        comparative_policy=comparative_discovery_policy(
            {**s,'sync_scope':rep.get('sync_scope') or scope or 'legacy_acquisition'},'live_closed')
        cfg=dict(run_id=run_id,manifest=str(man),acquisition_receipt=str(receipt),output_dir=str(out),intellectual_arm='enhanced',native_enabled=True,native_max_attempts=s['run_max_attempts'],native_weight_cap=s['weight_cap'],native_workers=s['workers'],acquisition_ledger=str(ledger),run_max_attempts=s['run_max_attempts'],domain_caps=caps,basis_enabled=False,basis_retired=True,basis_qualified_tools=[],basis_policy=None,basis_private_root=str(s.get('basis_private_root') or root.parent/'basis_private'),comparative_discovery_required=comparative_policy['required'],comparative_discovery_policy=comparative_policy,**extra_cfg,**worker)
        if dynamic_candidate is not None:
            cfg['dynamic_candidate']=dynamic_candidate
        write_json(config_path(run,'c01'),cfg)
        r=Research(cfg)
        try:header=r.evidence_summary()
        finally:r.close()
        write_json(owner/'EVIDENCE_CAPABILITIES.json',header)
        update(run,comparative_discovery_policy=comparative_policy)
        update(run,status='c01_ready',cutoff_ms=rep['cutoff_ms'],acquisition_report_sha256=digest(ev/'acquisition_report.json'),acquisition_status=rep['klines_status'],sync_scope=rep.get('sync_scope'),suggested_analytical_scope=rep.get('suggested_analytical_scope'),universe_hash=rep.get('universe_hash'),prior_state_revision=prior_state_rev)
        basis_health={'state':'retired','status':'retired','active':False,'probe_executed':False,'remaining_research':0,'remaining_total':0,'reason':'basis_permanently_excluded'}
        update(run,basis_health=basis_health)
        return dict(run_id=run_id,run_dir=str(run),collector_binding=cfg.get('collector_binding',{'status':'disabled'}),basis_health=basis_health,cutoff_ms=rep['cutoff_ms'],cutoff_utc=rep['cutoff_utc'],config=str(config_path(run,'c01')),evidence_dir=str(ev),capability_header=str(owner/'EVIDENCE_CAPABILITIES.json'),preflight_report=str(owner/'preflight_attention.json') if (owner/'preflight_attention.json').is_file() else None,c01_digest_document='analysis/c01_digest.json' if not enabled and (ev/'analysis'/'c01_digest.json').is_file() else None,c01_v131_context_sha256=extra_cfg.get('c01_v131_context_sha256'),c01_c02_v131_enabled=enabled,c01_v131_context=str(c01_v131_path) if c01_v131_path else None,c02_digest_sanitized=str(c02_digest_sanitized_path) if c02_digest_sanitized_path else None,prior_c02_carryover=prior_c02,market_context_output=str(research/'MARKET_CONTEXT.md'),external_source_dir=str(research/'external'),previous_context=prior,coverage=header['histories'],sync_scope=rep.get('sync_scope'),suggested_analytical_scope=rep.get('suggested_analytical_scope'),native_enabled=header['native_enabled'],basis_enabled=header['basis_enabled'],novel_python_enabled=header['novel_python_enabled'],worker_status=worker['worker_status'])
    except BaseException as exc:
        update(run,status='acquisition_failed_or_interrupted',error=type(exc).__name__+': '+str(exc)[:400]);raise

def attach(s,run_id):
    run=run_dir(s,run_id);st=read(state_path(run));research=run/'research';owner=run/'owner'
    with acq._file_lock(owner/'lifecycle.lock',timeout_s=120):
        st=read(state_path(run))
        if st['status']!='c01_ready':raise ValueError('expected c01_ready; do not overwrite a sealed context')
        if st.get('lease_token') is not None:
            renew_lease(_state_dir(s),lease_token=st['lease_token'],fencing_generation=st.get('fencing_generation'),run_id=run_id,phase='c03_ready')
        source=research/'MARKET_CONTEXT.md'
        if not source.is_file() or not source.read_text(encoding='utf-8-sig').strip():raise ValueError('C01 report missing')
        cfg=read(config_path(run,'c01'));context=owner/'MARKET_CONTEXT.md'
        c02_json=research/'C02_ANTICIPATION.json';c02=research/'C02_OUTPUT.md'
        enabled=cfg.get('c01_c02_v131_enabled') is True
        narrative=source.read_text(encoding='utf-8-sig');c02_payload=None;c02_text=None;stamp=None
        if enabled or c02_json.is_file():
            from c01_c02_context import validate_c02_anticipation, render_c02_output_md, render_c01_context_md
            if c02_json.is_symlink() or not c02_json.is_file():raise ValueError('new v1.3.1 run requires C02_ANTICIPATION.json; use limited/empty with honest rationale')
            c02_payload=read(c02_json);kwargs={}
            if enabled:
                ctx_p=Path(cfg['c01_v131_context'])
                if ctx_p.is_symlink() or digest(ctx_p)!=cfg['c01_v131_context_sha256']:raise ValueError('C01 context hash mismatch')
                ctx=read(ctx_p)
                for key in ('c01_reference_membership','c02_digest_sanitized'):
                    if key=='c02_digest_sanitized' and not cfg.get(key):continue
                    f=Path(cfg[key])
                    if f.is_symlink() or digest(f)!=cfg[key+'_sha256']:raise ValueError('C01 context hash mismatch: '+key)
                prior_info=cfg.get('prior_c02_carryover');prior_payload={}
                if prior_info:
                    prior_p=Path(prior_info['c02_anticipation'])
                    if digest(prior_p)!=prior_info['c02_anticipation_sha256']:raise ValueError('prior C02 changed')
                    prior_payload=read(prior_p)
                kwargs=dict(source_run_id=run_id,cutoff_ms=st['cutoff_ms'],context_sha256=cfg['c01_v131_context_sha256'],context=ctx,prior=prior_payload)
            from diagnostic_spans import SpanRecorder
            with SpanRecorder(owner/'research_task_spans.jsonl',run_id=run_id,component='C02').span(
                'seal_anticipation',stage='c02_artifact_validation',
                meta={'host_model_time':'unattributed','scope':'local_validation_and_rendering'},
            ):
                c02_val=validate_c02_anticipation(c02_payload,**kwargs)
                if not c02_val['valid']:raise ValueError('Invalid C02_ANTICIPATION.json: '+'; '.join(c02_val['errors']))
                c02_text=render_c02_output_md(c02_payload)
            if enabled:
                narrative=re.sub(r'<!-- c01-v131-context:start -->.*?<!-- c01-v131-context:end -->','',narrative,flags=re.S)
                narrative=narrative.rstrip()+'\n\n'+render_c01_context_md(ctx)
        elif c02.is_file() and c02.read_text(encoding='utf-8-sig').strip():
            c02_text=c02.read_text(encoding='utf-8-sig')
        external_root=owner/'external';docs={};invalid=[];external_bytes={};external_records={}
        for p in sorted((research/'external').glob('*.json')):
            try:
                if p.is_symlink():raise ValueError('symlink not allowed')
                data=p.read_bytes();v=json.loads(data.decode('utf-8-sig'))
                dt=datetime.fromisoformat(v['retrieved_utc'].replace('Z','+00:00'))
                if dt.tzinfo is None or not isinstance(v['claim'],str) or not v['claim'].strip() or v['status'] not in ('verified','reported','unverified'):raise ValueError('external record fields/status')
                url=v.get('url')
                if url and (not isinstance(url,str) or not url.startswith(('https://','http://'))):raise ValueError('external source URL')
                if v['status'] in ('verified','reported') and not url:raise ValueError('source URL required for verified/reported claim')
                dest=external_root/p.name;key='external/'+p.name
                docs[key]=dict(file=str(dest),sha256=hashlib.sha256(data).hexdigest(),kind='external',available_ms=int(dt.timestamp()*1000))
                external_bytes[key]=data;external_records[key]=v
            except (OSError,ValueError,KeyError,TypeError,AttributeError,OverflowError):invalid.append(p.name)
        if enabled:
            from c01_c02_context import format_catalyst_freshness
            check_clock=now_ms()
            # Evidence-bound source-specific news status. No model-asserted fresh status.
            proposed=research/'C01_CATALYST.json'
            req=read(proposed) if proposed.is_file() and not proposed.is_symlink() else {}
            if not isinstance(req,dict):raise ValueError('C01_CATALYST must be JSON object')
            status=req.get('status','not_checked');source_ref=req.get('source')
            if status=='fresh':
                d=docs.get(source_ref) if isinstance(source_ref,str) else None
                if not d or not (st['started_ms']//1000)*1000<=d['available_ms']<=check_clock or external_records[source_ref].get('status')!='verified':
                    raise ValueError('fresh catalyst requires current verified external source')
                verified_utc=datetime.fromtimestamp(d['available_ms']/1000,timezone.utc).isoformat()
            elif status=='carried_forward':
                previous=cfg.get('prior_c02_carryover') or {}
                old_path=Path(previous['c02_anticipation']).parent/'c01_catalyst_freshness.json' if previous else None
                old_cfg=read(old_path.parent/'c03_config.json') if old_path and old_path.is_file() else {}
                if not old_path or not old_path.is_file() or digest(old_path)!=old_cfg.get('c01_catalyst_freshness_sha256'):
                    raise ValueError('carried-forward catalyst requires intact prior verification')
                old_stamp=read(old_path)
                verified_utc=old_stamp.get('verified_utc')
                if not verified_utc:raise ValueError('prior catalyst not verified')
                source_ref={'prior_run_id':previous['run_id'],'prior_stamp_sha256':digest(old_path)}
                # Carry only the actual prior event, never a substituted unnamed event.
                req={'upcoming_event':old_stamp.get('upcoming_event') or old_stamp.get('past_event_unverified'),'event_time_ms':old_stamp.get('event_time_ms')}
            else:verified_utc=None;source_ref=None
            event_ms=req.get('event_time_ms')
            if event_ms is not None and (type(event_ms) is not int or event_ms<0):raise ValueError('invalid catalyst event time')
            if event_ms is None and req.get('upcoming_event'):raise ValueError('upcoming event requires timestamp')
            stamp=format_catalyst_freshness(status,verified_utc=verified_utc,cutoff_ms=check_clock,upcoming_event=req.get('upcoming_event'),event_time_ms=event_ms)
            stamp['verified_source']=source_ref
            stamp['note']='Fresh applies only to cited source; not exhaustive news coverage. Unverified elapsed event outcomes remain unknown.'
            narrative=re.sub(r'<!-- c01-v131-catalyst:start -->.*?<!-- c01-v131-catalyst:end -->','',narrative,flags=re.S)
            narrative=narrative.rstrip()+'\n\n<!-- c01-v131-catalyst:start -->\n- Catalyst freshness (seal time): '+json.dumps(stamp,ensure_ascii=False,allow_nan=False)+'\n<!-- c01-v131-catalyst:end -->\n'
        # All semantic validation above is read-only. Existing lifecycle lock
        # protects seal; c03_ready is published last, never on validation failure.
        if c02_payload is not None:
            p_json=owner/'C02_ANTICIPATION.json';write_json(p_json,c02_payload)
            cfg.update(c02_anticipation=str(p_json),c02_anticipation_sha256=digest(p_json),c02_anticipation_available_ms=now_ms(),c02_anticipation_status=c02_val['anticipation_status'],c02_anticipation_lens_count=c02_val['lens_count'])
            c02.write_text(c02_text,encoding='utf-8')
        if enabled:source.write_text(narrative,encoding='utf-8')
        shutil.copyfile(source,context)
        cfg.update(market_context=str(context),market_context_sha256=digest(context),market_context_available_ms=now_ms())
        if c02_text is not None:
            p=owner/'C02_OUTPUT.md';shutil.copyfile(c02,p)
            if s.get('single_c02_artifact_for_c03', False):
                cfg.update(c02_output_owner_only=str(p),c02_output_sha256=digest(p),c02_single_canonical_artifact=True)
            else:
                cfg.update(c02_output=str(p),c02_output_sha256=digest(p),c02_output_available_ms=now_ms())
        external_root.mkdir(exist_ok=True)
        for k,data in external_bytes.items():Path(docs[k]['file']).write_bytes(data)
        if enabled:
            stamp_p=owner/'c01_catalyst_freshness.json';write_json(stamp_p,stamp)
            cfg.update(c01_catalyst_freshness=str(stamp_p),c01_catalyst_freshness_sha256=digest(stamp_p),c01_catalyst_freshness_available_ms=check_clock)
        cfg.update(external_root=str(external_root),external_documents=docs)
        write_json(config_path(run,'c03'),cfg)
        r=Research(cfg)
        try:header=r.evidence_summary();r.context()
        finally:r.close()
        write_json(owner/'EVIDENCE_CAPABILITIES.json',header)
        update(run,status='c03_ready',market_context_sha256=cfg['market_context_sha256'],external_records=len(docs),invalid_external_records=invalid)
        return dict(run_id=run_id,config=str(config_path(run,'c03')),capability_header=str(owner/'EVIDENCE_CAPABILITIES.json'),report_output=str(research/'c03_out'/'C03_RESEARCH.md'),external_records=len(docs),invalid_external_records=invalid,cutoff_ms=st['cutoff_ms'])

def _run_scoped_observation(run,run_id,cfg,e,symbols,lanes,depth,*,post_publication=False):
    if not symbols:raise ValueError('explicit targeted symbol scope required')
    lanes=lanes or []
    if len(set(lanes))!=len(lanes) or any(l not in LANES for l in lanes):raise ValueError('invalid lanes')
    if lanes:core._integer(depth,'depth')
    if not lanes and depth is not None:raise ValueError('depth only with lanes')
    dest=run/'research'/'later_observations'/uuid.uuid4().hex;dest.mkdir(parents=True)
    c=acq.public_client(cfg['native_max_attempts'],cfg['native_weight_cap'],ledger_path=cfg['acquisition_ledger'],run_id=run_id,run_max_attempts=cfg['run_max_attempts'],domain_caps=cfg.get('domain_caps'))
    note='Post-publication scoped observation only. Does not modify frozen snapshot or advance last_complete_cutoff_ms.' if post_publication else 'Later observation only. Do not join as if measured at original cutoff.'
    summary=dict(run_id=run_id,original_cutoff_ms=e.cutoff,started_ms=now_ms(),status='partial',post_publication=bool(post_publication),snapshot_rows=[],closed_histories=[],errors=[],note=note)
    try:
        cutoff=int(c.get('/fapi/v1/time',{},tag='selective_revalidation_time')['serverTime']);summary['observation_cutoff_ms']=cutoff
        if cutoff<e.cutoff:raise ValueError('provider time precedes original cutoff')
        for symbol in symbols:
            try:
                raw=c.get('/fapi/v1/ticker/24hr',{'symbol':symbol},tag='selective_revalidation_ticker');p=dest/f'ticker_{symbol}.json';write_json(p,raw);summary['snapshot_rows'].append(dict(symbol=symbol,lastPrice=raw.get('lastPrice'),provider_closeTime=raw.get('closeTime'),retrieved_ms=now_ms(),file=p.name,sha256=digest(p)))
            except Exception as exc:summary['errors'].append(dict(symbol=symbol,error=type(exc).__name__+': '+str(exc)[:180]));break
        if lanes and not c.stopped:
            rep=acq.acquire_histories(c,symbols,lanes,cutoff,dest,depths={l:depth for l in lanes},workers=cfg['native_workers'])
            for (sym,lane),v in rep['results'].items():
                p=dest/f'klines_{sym}_{lane}.csv'
                if v and v.get('published') and p.is_file():
                    rows=core.load_klines_csv(str(p));summary['closed_histories'].append(dict(symbol=sym,lane=lane,bars=len(rows),last_close_ms=rows[-1]['ct'],close=rows[-1]['c'],file=p.name,sha256=digest(p)))
            summary['errors'].extend(rep['errors']);summary['unpublished']=rep['unpublished']
        summary['status']='observed' if not summary['errors'] and len(summary['snapshot_rows'])==len(symbols) and len(summary['closed_histories'])==len(symbols)*len(lanes) else 'partial'
    except Exception as exc:summary['errors'].append(dict(error=type(exc).__name__+': '+str(exc)[:200]))
    finally:
        summary['finished_ms']=now_ms();summary['call_receipts']=c.calls;summary['ledger_summary']=c.ledger.summary();write_json(dest/'observation.json',summary);c.transport.close()
    return {k:v for k,v in summary.items() if k not in ('call_receipts','ledger_summary')}|{'observation_file':str(dest/'observation.json')}

def revalidate(s,run_id,symbols,lanes=None,depth=None,authorized=False):
    """Separate later observation. Never rewrites rev-000 or exposes a mixed-anchor handle."""
    if not authorized or not s['public_network_authorized']:raise PermissionError('owner public read-only authorization required')
    run=run_dir(s,run_id);st=read(state_path(run))
    if st['status']!='c03_ready':raise ValueError('revalidation only for active C03 handoff')
    cfg=read(config_path(run,'c03'));e=Evidence(cfg['manifest'],receipt=cfg['acquisition_receipt'],expected_run_id=run_id);e.scope(symbols)
    return _run_scoped_observation(run,run_id,cfg,e,symbols,lanes,depth,post_publication=False)

def observe_published(s,run_id,symbols,lanes=None,depth=None,authorized=False):
    """Separately authorized post-publication scoped observation for C04 reassessment.
    Preserves revalidate() guard for c03_ready, never mutates frozen snapshot or advances last_complete_cutoff_ms.
    """
    if not authorized or not s['public_network_authorized']:raise PermissionError('owner public read-only authorization required')
    run=run_dir(s,run_id);st=read(state_path(run))
    if st['status'] not in ('published','published_partial','published_degraded'):raise ValueError('observe_published requires an already-published run')
    man_p=run/'run_manifest.json'
    if not man_p.is_file():raise ValueError('published run missing run_manifest.json')
    man=read(man_p)
    if man.get('run_id')!=run_id or man.get('cutoff_ms')!=st.get('cutoff_ms'):raise ValueError('published run manifest identity mismatch')
    cfg=read(config_path(run,'c03'));e=Evidence(cfg['manifest'],receipt=cfg['acquisition_receipt'],expected_run_id=run_id);e.scope(symbols)
    return _run_scoped_observation(run,run_id,cfg,e,symbols,lanes,depth,post_publication=True)

def _maybe_auto_prepare_c04(s,run_id,*,c04_invoker=None):
    """Opt-in Session1->2 automation (settings auto_prepare_c04_session).

    Runs prepare_c04_session immediately after durable C03 publication so
    C04 starts without an operator-triggered stall, using the same Market
    Researcher identity with fresh context. If `c04_invoker` is supplied,
    invokes it with the generated invocation spec. Never raises: a
    preparation/invocation failure is reported in run state and publication stands.
    """
    try:
        from c04_orchestrator import prepare_c04_session
        c04_ledger=s.get('c04_acquisition_ledger')
        if c04_ledger is None:
            raw_s_ledger=s.get('acquisition_ledger')
            if raw_s_ledger is not None:
                import c03_acquisition as _acq
                _acq.validate_ledger_path(raw_s_ledger)
                c04_ledger=raw_s_ledger
        res=prepare_c04_session(
            runs_dir=s['runs_dir'],
            state_dir=_state_dir(s),
            run_id=run_id,
            release_dir=s.get('c04_release_dir'),
            live_native_enabled=bool(s.get('c04_live_native_enabled', s.get('native_enabled', s.get('public_network_authorized', False)))),
            collector_v4_path=s.get('collector_v4_path'),
            acquisition_ledger=c04_ledger,
            market_researcher_identity=s.get('market_researcher_identity','market_researcher'),
            structural_index_enabled=s.get('structural_index_enabled', True),
        )
        out={'status':'prepared','c04_dir':res.get('c04_dir'),'c04_handoff_path':res.get('c04_handoff_path'),
             'c04_invocation_path':res.get('c04_invocation_path'),
             'clock_mode':res.get('clock_mode'),
             'market_researcher_identity':res.get('market_researcher_identity'),
             'candidate_dossier_count':res.get('candidate_dossier_count'),
             'candidate_dossier_synthesis':res.get('candidate_dossier_synthesis')}
        if callable(c04_invoker) and res.get('c04_invocation_path'):
            try:
                inv_spec=json.loads(Path(res['c04_invocation_path']).read_text(encoding='utf-8'))
                out['invocation_result']=c04_invoker(inv_spec)
                out['status']='prepared_and_invoked'
            except Exception as exc:
                out['invocation_status']='failed'
                out['invocation_error']=f'{type(exc).__name__}: {exc}'[:300]
        return out
    except Exception as exc:
        return {'status':'failed','error':f'{type(exc).__name__}: {exc}'[:300]}

def _maybe_record_bandwidth(s,run_id,out):
    """Best-effort recording of this run's measured native bytes in the daily SQLite ledger."""
    try:
        rep_ev=out/'report_evidence.json'
        if not rep_ev.is_file():return None
        ledger_sum=(read(rep_ev) or {}).get('ledger_summary')
        if not isinstance(ledger_sum,dict):return None
        from shared_evidence import DailyBandwidthLedger
        bw_path=Path(s.get('bandwidth_ledger_path') or (_state_dir(s)/'bandwidth_ledger.sqlite3'))
        DailyBandwidthLedger(bw_path).record_run_native(run_id,ledger_sum,transport='rest',component='c01_c03')
        return {'status':'recorded','path':str(bw_path),'bytes_rx_total':ledger_sum.get('bytes_rx_total')}
    except Exception as exc:
        return {'status':'failed','error':f'{type(exc).__name__}: {exc}'[:240]}

def _emit_research_diagnostics(run, run_id, st, out, prov, acq_rep, handover_path, all_result_handles, finished_ms):
    """Emit compact owner/research_diagnostics.json (WP5.4) without changing discovery or scoring."""
    try:
        import c03_tool as _c3t
        import diagnostic_spans as _ds
        trace_p = out / 'c03_tool_trace.jsonl'
        trace_sum = _c3t.summarize_c03_trace(trace_p) if trace_p.is_file() else {'status': 'missing', 'total_calls': 0}
        inspected_handles = set()
        if trace_p.is_file():
            for line in trace_p.read_text(encoding='utf-8', errors='replace').splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    if rec.get('tool') in ('inspect_result_table', 'artifact', 'join_results'):
                        a_obj = rec.get('args') or {}
                        for k in ('handle', 'handle_id', 'left', 'right'):
                            v = a_obj.get(k)
                            if isinstance(v, str) and re.fullmatch(r'[a-f0-9]{32}', v):
                                inspected_handles.add(v)
                        for h_item in (a_obj.get('handles') or ()):
                            if isinstance(h_item, str) and re.fullmatch(r'[a-f0-9]{32}', h_item):
                                inspected_handles.add(h_item)
                except ValueError:
                    continue
        ho_obj = read(handover_path) if handover_path.is_file() else {}
        ho_priority = ho_obj.get('priority') or []
        ho_reserve = ho_obj.get('reserve') or []
        ho_handles = set()
        for tier in (ho_priority, ho_reserve):
            for it in tier:
                if isinstance(it, dict):
                    for hk in ('evidence_handles', 'dossier_handles'):
                        for h in (it.get(hk) or ()):
                            if isinstance(h, str):
                                ho_handles.add(h)
        spans_all = []
        for sp_p in (run / 'c01_evidence' / 'raw' / 'c01_task_spans.jsonl', out / 'c03_task_spans.jsonl', run / 'owner' / 'research_task_spans.jsonl'):
            if sp_p.is_file():
                spans_all.extend(_ds.load_spans_jsonl(sp_p))
        started_ms = st.get('started_ms') or st.get('created_ms')
        total_wall = max(0, int(finished_ms) - int(started_ms)) if isinstance(started_ms, int) else None
        diag = {
            'schema': 'openbot-research-diagnostics-v1',
            'run_id': run_id,
            'cutoff_ms': st.get('cutoff_ms'),
            'status': st.get('status'),
            'sync_scope': st.get('sync_scope'),
            'stage_funnel': {
                'eligible_coin_count': acq_rep.get('eligible_coin_count'),
                'cohort_count': acq_rep.get('cohort_count'),
                'handover_priority_count': len(ho_priority),
                'handover_reserve_count': len(ho_reserve),
                'handover_total_count': len(ho_priority) + len(ho_reserve),
                'comparison': ((prov or {}).get('independent_discovery') or {}).get('audit', {}).get('comparative_population'),
                'comparison_decisions_count': len(((prov or {}).get('independent_discovery') or {}).get('audit', {}).get('comparative_decisions') or []),
            },
            'handle_utilization': {
                'handles_created_count': len(all_result_handles),
                'handles_tool_inspected_count': len(inspected_handles & set(all_result_handles)),
                'handles_bound_in_report_count': len((prov or {}).get('evidence_handles') or {}),
                'handles_referenced_in_handover_count': len(ho_handles & set(all_result_handles)),
                'note': 'Observable tool-call and report-binding counts only; does not measure internal LLM reading or comprehension.',
            },
            'c03_trace_summary': trace_sum,
            'lifecycle_timestamps_ms': {
                'started_ms': started_ms,
                'acquisition_start_ms': acq_rep.get('acquisition_start_ms'),
                'acquisition_end_ms': acq_rep.get('acquisition_end_ms'),
                'finished_ms': finished_ms,
            },
            'task_spans_summary': _ds.summarize_spans(spans_all, total_wall_ms=total_wall),
            'execution_authorized': False,
        }
        out_p = run / 'owner' / 'research_diagnostics.json'
        write_json(out_p, diag)
        return str(out_p)
    except Exception:
        return None


def finish(s,run_id,partial=False,degraded=False,*,release_lease_on_finish=None,c04_invoker=None):
    run=run_dir(s,run_id);owner=run/'owner';research=run/'research'
    _fin_t0 = now_ms()
    with acq._file_lock(owner/'lifecycle.lock',timeout_s=120):
        st=read(state_path(run))
        if st['status']!='c03_ready':raise ValueError('expected active C03 run')
        if st.get('lease_token') is not None:
            verify_lease(_state_dir(s),lease_token=st['lease_token'],fencing_generation=st.get('fencing_generation'),run_id=run_id,require_active=True)
        cfg=read(config_path(run,'c03'));out=Path(cfg['output_dir']);report=out/'C03_RESEARCH.md';prov=read(out/'report_evidence.json')
        ev=Evidence(cfg['manifest'],receipt=cfg['acquisition_receipt'],expected_run_id=run_id)
        if prov.get('run_id')!=run_id or prov.get('cutoff_ms')!=st['cutoff_ms'] or prov.get('manifest_sha256')!=ev.manifest_sha or prov.get('report_sha256')!=digest(report):raise ValueError('report identity/hash mismatch')
        if prov['context_inputs']['market_context']['sha256']!=cfg['market_context_sha256'] or digest(Path(cfg['market_context']))!=cfg['market_context_sha256'] or digest(research/'MARKET_CONTEXT.md')!=cfg['market_context_sha256']:raise ValueError('report context mismatch')
        original_path=config_path(run,'c01')
        original=read(original_path) if original_path.is_file() else {}
        if st.get('release')=='1.3.1-dev' and original.get('c01_c02_v131_enabled') is not True:raise ValueError('missing owner activation binding')
        if (original.get('c01_c02_v131_enabled') is True)!=(cfg.get('c01_c02_v131_enabled') is True):raise ValueError('changed C01/C02 upgrade activation')
        policy=original.get('comparative_discovery_policy')
        if st.get('comparative_discovery_policy') is not None and st['comparative_discovery_policy']!=policy:
            raise ValueError('missing or changed sealed comparative discovery policy')
        if policy is not None and (cfg.get('comparative_discovery_policy')!=policy or cfg.get('comparative_discovery_required') is not policy['required']):
            raise ValueError('changed comparative discovery policy')
        comparative_required=bool(policy and policy['required'])
        if cfg.get('c01_c02_v131_enabled') is True:
            required=('c01_v131_context','c02_anticipation','c02_output','c01_catalyst_freshness','c01_reference_membership')
            for k in required:
                if not cfg.get(k) or not cfg.get(k+'_sha256'):raise ValueError('missing v1.3.1 context binding: '+k)
            # Sanitized digest is optional only if unavailable at start; never drop a pinned one.
            if original.get('c02_digest_sanitized') and (cfg.get('c02_digest_sanitized')!=original['c02_digest_sanitized'] or cfg.get('c02_digest_sanitized_sha256')!=original['c02_digest_sanitized_sha256']):raise ValueError('missing/changed sanitized digest binding')
            for k in ('c01_v131_context','c02_digest_sanitized','c02_anticipation','c02_output','c01_catalyst_freshness'):
                if cfg.get(k) and (digest(Path(cfg[k]))!=cfg[k+'_sha256'] or prov['context_inputs'].get(k,{}).get('sha256')!=cfg[k+'_sha256']):raise ValueError('v1.3.1 context changed: '+k)
            if digest(Path(cfg['c01_reference_membership']))!=cfg['c01_reference_membership_sha256']:raise ValueError('C01 reference membership changed')
        if comparative_required or cfg.get('c01_c02_v131_enabled') is True or prov.get('independent_discovery'):
            from c01_c02_context import validate_c03_independent_discovery
            from c03_evidence import ResultStore
            independent=prov.get('independent_discovery') or {}
            rec=independent.get('record')
            audit=validate_c03_independent_discovery(rec,evidence=ev,store=ResultStore(out/'results'),comparative_required=comparative_required)
            if not audit['valid'] or audit!=independent.get('audit'):raise ValueError('invalid or mismatched independent discovery receipt')
            if rec.get('status')=='exception' and not (partial or degraded):raise ValueError('independent discovery exception requires partial/degraded publication')
            cited=set(rec.get('evidence_handles') or [])
            cited.update(h for item in audit.get('comparative_decisions',[]) for h in item['evidence_handles'])
            if not cited<=set(prov['evidence_handles']):raise ValueError('independent discovery handles not bound to report')
        for name,doc in cfg.get('external_documents',{}).items():
            if digest(Path(doc['file']))!=doc['sha256']:raise ValueError('external source changed: '+name)
        for h,v in prov['evidence_handles'].items():
            if not re.fullmatch('[a-f0-9]{32}',h) or digest(out/'results'/(h+'.json'))!=v['sha256']:raise ValueError('result handle mismatch')
        observations=[];later_obs_kv={}
        for p in sorted((research/'later_observations').glob('*/observation.json')):
            ob=read(p)
            if ob.get('run_id')!=run_id or ob.get('original_cutoff_ms')!=st['cutoff_ms']:raise ValueError('later observation identity mismatch')
            for item in ob.get('snapshot_rows',[])+ob.get('closed_histories',[]):
                f=(p.parent/item['file']).resolve()
                if f.parent!=p.parent.resolve() or digest(f)!=item['sha256']:raise ValueError('later observation source mismatch')
            observations.append(dict(file=str(p.relative_to(run)),sha256=digest(p)))
            later_obs_kv[str(p.relative_to(run))]=ob|{'observed_ms':ob.get('observation_cutoff_ms')}
        handover_info=None
        snapshot_manifest=None
        state_pub_info=None
        use_v2=_use_v2_cache(s)
        handover_path=out/'c03_handover.json'
        cand_state_path=research/'intelligence_state_candidate.json'
        is_complete_pub=(not partial and not degraded)
        if use_v2 and is_complete_pub:
            # Finding 4: prevent successful complete publication from silently omitting handover or state update.
            if not handover_path.is_file():
                raise ValueError('Complete publication requires research/c03_out/c03_handover.json (use --partial or --degraded if incomplete)')
            if not cand_state_path.is_file():
                raise ValueError('Complete publication requires research/intelligence_state_candidate.json (use --partial or --degraded if incomplete)')
        acq_rep=read(run/'c01_evidence'/'acquisition_report.json') if (run/'c01_evidence'/'acquisition_report.json').is_file() else {}
        tax_path=run/'c01_evidence'/'raw'/'universe_taxonomy_v2.json'
        tax_obj=read(tax_path) if tax_path.is_file() else {}
        all_result_handles={p.stem for p in (out/'results').glob('*.json') if re.fullmatch(r'[a-f0-9]{32}',p.stem)}
        known_syms=set(tax_obj.get('eligible_all') or ev.symbols) if tax_obj else None
        if handover_path.is_file():
            ho_obj=read(handover_path)
            handover_info=ho.validate_handover(
                ho_obj,
                known_handles=all_result_handles,
                expected_run_id=run_id,
                expected_cutoff_ms=st['cutoff_ms'],
                expected_eligible_coin=acq_rep.get('eligible_coin_count'),
                known_symbols=known_syms,
            )
            audit=((prov.get('independent_discovery') or {}).get('audit') or {})
            if ho_obj.get('c02_context') is not None:
                if not cfg.get('c02_anticipation'):
                    raise ValueError('C03 handover C02 context has no sealed anticipation')
                from c01_c02_context import validate_c03_lens_lineage
                from c03_evidence import ResultStore
                anticipation_path = Path(cfg['c02_anticipation'])
                if digest(anticipation_path) != cfg['c02_anticipation_sha256']:
                    raise ValueError('sealed C02 anticipation changed before C03 publication')
                lens_audit = validate_c03_lens_lineage(
                    ho_obj, anticipation=read(anticipation_path), source_sha256=cfg['c02_anticipation_sha256'],
                    evidence=ev, store=ResultStore(out/'results'),
                    comparative_handle=(audit.get('comparative_population') or {}).get('handle'),
                )
                handover_info = {**handover_info, 'c02_lineage': lens_audit}
            compared={item['symbol']:item['disposition'] for item in audit.get('comparative_decisions') or ()}
            if compared:
                transfer_policy={'priority':{'develop'},'reserve':{'reserve','monitor','develop'}}
                transfers={}
                for tier, acceptable in transfer_policy.items():
                    names={item['symbol'] for item in ho_obj.get(tier) or ()}
                    contradicted={symbol for symbol in names & compared.keys() if compared[symbol] not in acceptable}
                    if contradicted:
                        raise ValueError(f"comparison conflicts with {tier} handover for {', '.join(sorted(contradicted))}")
                    transfers[tier]={'compared':len(names & compared.keys()),'comparison_unreported':len(names - compared.keys())}
                handover_info={**handover_info,'comparison_transfer':transfers}
            # v1.3: evidence-qualified dossier transfer gate (declared dossiers only).
            if any(isinstance(it,dict) and it.get('dossier_handles') is not None for tier in ('priority','reserve') for it in (ho_obj.get(tier) or ())):
                from c03_dossier import qualify_candidate_dossiers
                from c04_context import EvidenceReader
                def _load_result(h):
                    return read(out/'results'/(h+'.json'))
                declared_dossiers=qualify_candidate_dossiers(ho_obj,_load_result,expected_cutoff_ms=st['cutoff_ms'])
                staged=(ist.load_staging_registry(out/'evidence_staging_registry.json') or {}).get('entries', {})
                dossier_reader=EvidenceReader(staged, Path(s['runs_dir']).resolve(), now_ms())
                checked=[]
                for dossier in declared_dossiers:
                    source=dossier_reader.inspect(dossier['handle'])
                    checked.append({**{k:dossier[k] for k in ('handle','opportunity_id','symbol','lane')},
                                    'qualified':source['eligible'],'source_status':source['status']})
                handover_info={**(handover_info or {}), 'dossier_declarations':checked,
                               'qualified_dossiers':[item for item in checked if item['qualified']]}
        if use_v2:
            st_dir=_state_dir(s)
            # Collect ALL consumed inputs for immutable evidence_snapshot.sqlite (Finding 4)
            snap_kv={};pos_kv={};ext_kv={};spec_kv={};vis_kv={}
            ev_raw=run/'c01_evidence'/'raw'
            for name in ('ticker24h','premium_all','funding_info','server_time'):
                fp=ev_raw/f'{name}.json'
                if fp.is_file():snap_kv[name]={'observed_ms':st['cutoff_ms'],'data':read(fp)}
            ev_pos=run/'c01_evidence'/'positioning'
            if ev_pos.is_dir():
                for fp in sorted(ev_pos.glob('*.json')):
                    pos_kv[fp.stem]={'observed_ms':acq_rep.get('acquisition_end_ms'),'data':read(fp)}
            si_owner_p = owner / 'c01_structural_index.json'
            if cfg.get('structural_index_enabled', True) and cfg.get('structural_index_path'):
                if not si_owner_p.is_file() or digest(si_owner_p) != cfg.get('structural_index_sha256'):
                    raise ValueError('structural index changed before snapshot publication')
                si_obj = read(si_owner_p)
                if si_obj.get('cutoff_ms') != st['cutoff_ms']:
                    raise ValueError('structural index cutoff mismatch')
                meta = {k: v for k, v in si_obj.items() if k != 'symbols'}
                ext_kv['c01_structural_index_meta'] = {'observed_ms': meta.get('available_ms'), 'data': meta}
                for sym, lanes in si_obj['symbols'].items():
                    ext_kv['c01_structural_symbol:' + sym] = {'observed_ms': meta.get('available_ms'), 'data': lanes}
            for name,doc in cfg.get('external_documents',{}).items():
                ep=Path(doc['file'])
                if ep.is_file():ext_kv[name]={'observed_ms':doc.get('available_ms'),'sha256':doc.get('sha256'),'data':read(ep)}
            for h_id in sorted(all_result_handles):
                rp=out/'results'/(h_id+'.json')
                robj=read(rp);tool=str((robj.get('provenance') or {}).get('tool') or '')
                if tool in ('basis_specialist','basis_profile','basis_table','composed_profile'):
                    spec_kv[h_id]={'observed_ms':(robj.get('provenance') or {}).get('retrieved_ms') or (robj.get('provenance') or {}).get('created_ms'),'tool':tool,'specialist_status':(robj.get('provenance') or {}).get('specialist_status'),'sha256':digest(rp)}
                elif tool in ('render_chart','render_executed_flow','prepare_visual_review','visual_adjudication'):
                    vis_kv[h_id]={'observed_ms':(robj.get('provenance') or {}).get('created_ms'),'tool':tool,'rows':robj.get('rows'),'sha256':digest(rp)}
            if not (run/'evidence_snapshot.sqlite').exists():
                # Finding 3: bind snapshot STRICTLY to hash-verified frozen run inputs (NEVER mutable market_cache_v2.sqlite!).
                ev_dir = run/'c01_evidence'
                ev_hashes = acq_rep.get('file_sha256') or {}
                def _verify_c01_rel(rel_p):
                    fp = (ev_dir / rel_p).resolve()
                    if ev_dir.resolve() not in fp.parents or not fp.is_file():
                        return None
                    if rel_p in ev_hashes and digest(fp) != ev_hashes[rel_p]:
                        raise ValueError(f'frozen c01_evidence file SHA-256 mismatch: {rel_p}')
                    return fp
                active_syms = list(ev.symbols)
                kline_root = (ev_dir / 'klines').resolve()
                kline_specs = [
                    {
                        'symbol': ent['symbol'], 'lane': ent['lane'],
                        'path': str(kline_root / ent['file']),
                        'sha256': ent['sha256'],
                        'allowed_root': str(kline_root),
                    }
                    for ent in (ev.obj.get('entries') or [])
                ]
                k1d_root = (ev_dir / 'klines_1d').resolve()
                for rel_1d, sha_1d in sorted(ev_hashes.items()):
                    if rel_1d.startswith('klines_1d/') and rel_1d.endswith('.csv'):
                        fname = Path(rel_1d).name
                        if fname.startswith('klines_') and fname.endswith('_1d.csv'):
                            sym_1d = fname[len('klines_'):-len('_1d.csv')]
                            if sym_1d in active_syms:
                                kline_specs.append({
                                    'symbol': sym_1d, 'lane': '1d',
                                    'path': str(k1d_root / fname),
                                    'sha256': sha_1d,
                                    'allowed_root': str(k1d_root),
                                })
                row_src_p = _verify_c01_rel('raw/kline_row_sources.json')
                row_sources_meta = read(row_src_p) if row_src_p else None
                frozen_cm_p = _verify_c01_rel('raw/frozen_contract_meta.json')
                if frozen_cm_p:
                    contract_meta_map = read(frozen_cm_p)
                elif _verify_c01_rel('raw/universe_taxonomy_v2.json'):
                    tax_meta = (tax_obj or {}).get('metadata') or {}
                    contract_meta_map = {
                        sym: {
                            'symbol': sym,
                            'contract_type': rec.get('contract_type', 'COIN'),
                            'is_gold_rwa': int(bool(rec.get('is_gold_rwa', False))),
                            'onboard_date': rec.get('onboardDate'),
                            'lifecycle_key': rec.get('lifecycle_key', f"{sym}:{rec.get('onboardDate')}"),
                            'in_top50_turnover': int(bool(rec.get('in_top50_turnover', False))),
                            'exchange_status': rec.get('exchange_status', 'TRADING'),
                            'underlying_sub_type': json.dumps(rec.get('underlyingSubType') or [], ensure_ascii=False),
                        }
                        for sym, rec in tax_meta.items() if sym in active_syms
                    }
                else:
                    contract_meta_map = {}
                # Verify consequential raw/spot C01 files against acquisition_report hashes before recording lineage
                for rel_chk in ('raw/universe_taxonomy_v2.json', 'raw/cache_sync_report.json', 'raw/exchange_info.json', 'spot/spot_summary.json'):
                    _verify_c01_rel(rel_chk)
                lineage = {}
                for rel_lin in (
                    'owner/manifest.json', 'owner/acquisition_receipt.json', 'c01_evidence/acquisition_report.json',
                    'c01_evidence/raw/universe_taxonomy_v2.json', 'c01_evidence/raw/cache_sync_report.json',
                    'c01_evidence/raw/kline_row_sources.json', 'c01_evidence/raw/frozen_contract_meta.json',
                    'c01_evidence/raw/exchange_info.json', 'c01_evidence/spot/spot_summary.json',
                    'owner/preflight_attention.json', 'owner/prior_intelligence_snapshot.json',
                    'owner/MARKET_CONTEXT.md','owner/c01_v131_context.json','owner/c01_structural_index.json','owner/c01_reference_membership.json','owner/c02_digest_sanitized.json','owner/c01_catalyst_freshness.json','owner/C02_ANTICIPATION.json','owner/C02_OUTPUT.md', 'research/c03_out/C03_RESEARCH.md',
                    'research/c03_out/report_evidence.json', 'research/c03_out/c03_handover.json',
                    'research/c03_out/c03_tool_trace.jsonl', 'research/c03_out/evidence_staging_registry.json',
                    'research/intelligence_state_candidate.json',
                ):
                    lp = run / rel_lin
                    if lp.is_file():
                        lineage[rel_lin] = digest(lp)
                basis_auth=None
                basis_acct={'http_attempts':0,'analytical_attempts':0,'overhead_attempts':0,'unclassified_attempts':0,'retries':0,'failures':0,'cancelled_after_dispatch':0,'cache_hits':0,'alias':None,'by_label':{}}
                ledger_p=owner/'acquisition_ledger.json'
                if ledger_p.is_file():
                    try:
                        l_ba=(read(ledger_p).get('basis_accounting') or {})
                        for bk in ('http_attempts','analytical_attempts','overhead_attempts','unclassified_attempts','retries','failures','cancelled_after_dispatch','cache_hits'):
                            basis_acct[bk]=int(l_ba.get(bk,0))
                        basis_acct['alias']=l_ba.get('alias')
                        basis_acct['by_label']=dict(l_ba.get('by_label') or {})
                    except (OSError,ValueError,TypeError):pass
                if s.get('basis_enabled'):
                    sess_p=Path(cfg.get('basis_private_root',''))/'sessions'/run_id/'session.json'
                    if sess_p.is_file():
                        sd=read(sess_p);basis_auth={'alias':sd.get('alias'),'auth_status':sd.get('auth_status','unknown_auth')}
                    bhl_p=Path(cfg.get('basis_private_root',''))/'sessions'/run_id/'basis_http_ledger.json'
                    if bhl_p.is_file():
                        try:
                            bhl=read(bhl_p)
                            if int(bhl.get('http_attempts',0))>basis_acct['http_attempts']:
                                for bk in ('http_attempts','analytical_attempts','overhead_attempts','unclassified_attempts','retries','failures','cancelled_after_dispatch'):
                                    basis_acct[bk]=int(bhl.get(bk,0))
                                basis_acct['alias']=bhl.get('alias') or basis_acct['alias']
                                basis_acct['by_label']=dict(bhl.get('by_label') or {})
                        except (OSError,ValueError,TypeError):pass
                pub_ms=now_ms()
                snapshot_manifest=mc.export_evidence_snapshot_from_files(
                    run,run_id,active_syms,('1d','4h','1h','15m'),st['cutoff_ms'],
                    kline_specs,
                    contract_meta_map=contract_meta_map,
                    row_sources_meta=row_sources_meta,
                    eligible_count=acq_rep.get('eligible_coin_count',len(active_syms)),
                    lane_requested_symbols={'1d': sorted(set(acq_rep['daily_benchmark_symbols']).intersection(active_syms))}
                    if 'daily_benchmark_symbols' in acq_rep else None,
                    universe_hash=acq_rep.get('universe_hash'),
                    snapshots=snap_kv,positioning=pos_kv,external_records=ext_kv,
                    specialist_records=spec_kv,visual_records=vis_kv,later_observations=later_obs_kv,
                    timestamps={'anchor_cutoff_ms':st['cutoff_ms'],'live_observation_ms':acq_rep.get('acquisition_end_ms'),'decision_ms':pub_ms,'published_ms':pub_ms},
                    artifact_lineage=lineage,
                    extra_manifest={'release':st.get('release',VERSION),'sync_scope':st.get('sync_scope'),'basis_auth':basis_auth,'basis_accounting':basis_acct,'handover':handover_info},
                )
            if cand_state_path.is_file():
                cand_state=read(cand_state_path)
                exp_rev=st.get('prior_state_revision',0)
                prior_cur=ist.load_intelligence_state(st_dir/'intelligence_state.json')
                if cand_state.get('targeted_patch') or (st.get('sync_scope')=='targeted' and cand_state.get('schema')!=ist.STATE_SCHEMA):
                    if prior_cur is None:raise ValueError('targeted patch requires existing intelligence_state.json')
                    cand_state=ist.merge_targeted_update(prior_cur,cand_state)
                if degraded:
                    cand_state['publication_status']='published_degraded'
                elif partial and cand_state.get('publication_status')=='published':
                    cand_state['publication_status']='published_partial'
                # Stage 2 automatic evidence promotion (derive roots from state, handover, report_evidence,
                # MARKET_CONTEXT.md, C03_RESEARCH.md, and surviving prior state; exclude dead exploratory handles).
                staging_reg=ist.load_staging_registry(out/'evidence_staging_registry.json')
                ho_for_promo=read(handover_path) if handover_path.is_file() else None
                mc_txt=(owner/'MARKET_CONTEXT.md').read_text(encoding='utf-8-sig') if (owner/'MARKET_CONTEXT.md').is_file() else None
                c3_txt=report.read_text(encoding='utf-8-sig') if report.is_file() else None
                promo_summary=None
                if staging_reg is not None or cand_state.get('evidence_registry') is not None:
                    cand_state,promo_summary=ist.resolve_and_promote_evidence(
                        cand_state,
                        staging_registry=staging_reg,
                        prior_state=prior_cur,
                        report_evidence=prov,
                        handover=ho_for_promo,
                        market_context_text=mc_txt,
                        c03_report_text=c3_txt,
                        runs_root=Path(s['runs_dir']).resolve(),
                        current_run_id=run_id,
                    )
                lineage_audit=None
                if isinstance(ho_for_promo,dict):
                    lineage_audit=ist.reconcile_hypothesis_lineage(
                        cand_state, ho_for_promo, prior_cur, strict=bool(s.get('strict_hypothesis_lineage', False)),
                    )
                    context = ho_for_promo.get('c02_context')
                    if context is not None:
                        lens_ids = {(item['opportunity_id'], item['symbol']): item['source_lens_ids']
                                    for tier in ('priority', 'reserve') for item in ho_for_promo[tier]
                                    if item.get('source_lens_ids')}
                        for hypothesis in cand_state.get('hypotheses', []):
                            key = (hypothesis.get('opportunity_id') or hypothesis.get('id'), hypothesis.get('symbol'))
                            if key in lens_ids:
                                hypothesis.update(source_lens_ids=lens_ids[key], c02_source_sha256=context['source_sha256'])
                published=ist.publish_intelligence_state(
                    st_dir/'intelligence_state.json',cand_state,
                    expected_revision=exp_rev,
                    runs_root=Path(s['runs_dir']).resolve(),
                    require_disk_verification=True,
                    lease_token=st.get('lease_token'),
                    fencing_generation=st.get('fencing_generation'),
                    run_id=run_id,
                )
                state_pub_info={'revision':published['revision'],'publication_status':published['publication_status'],'scope_executed':published['scope_executed'],'last_complete_cutoff_ms':published['timestamps'].get('last_complete_cutoff_ms'),'evidence_promotion':promo_summary,'hypothesis_lineage_audit':lineage_audit}
        status='published_degraded' if degraded else ('published_partial' if partial else 'published')
        fin_ms=now_ms()
        try:
            import diagnostic_spans as _ds
            _ds.SpanRecorder(owner/'research_task_spans.jsonl',run_id=run_id,component='research_session').record(
                'finish_publish',started_ms=_fin_t0,ended_ms=fin_ms,stage='publication',meta={'status':status},
            )
        except Exception:
            pass
        st=update(run,status=status,finished_ms=fin_ms,report_sha256=digest(report),report_evidence_sha256=digest(out/'report_evidence.json'),report=str(report),observations=observations,handover=handover_info,run_manifest='run_manifest.json' if (snapshot_manifest or (run/'run_manifest.json').is_file()) else None,intelligence_state=state_pub_info,limitations_note='Publication integrity only; prose accuracy, capability scope and market relevance require evaluation.')
        if st.get('dynamic_candidate'):
            symbol=st['dynamic_candidate']['symbol']
            priority=read(handover_path).get('priority',[]) if handover_info else []
            decision='monitor_only'
            if not (partial or degraded):
                if any(item['symbol']==symbol for item in priority):
                    decision='promoted'
                elif audit.get('comparative_decisions') and any(
                    item['symbol']==symbol and item['disposition']=='reject' for item in audit['comparative_decisions']
                ):
                    decision='rejected'
            st=update(run,dynamic_queue_result=_resolve_dynamic_candidate(s,st,decision))
        rdiag_p=_emit_research_diagnostics(run,run_id,st,out,prov,acq_rep,handover_path,all_result_handles,fin_ms)
        if rdiag_p is not None:
            st=update(run,research_diagnostics_path=rdiag_p)
        auto_prepared=None
        if s.get('auto_prepare_c04_session') is True:
            auto_prepared=_maybe_auto_prepare_c04(s,run_id,c04_invoker=c04_invoker)
            st=update(run,c04_auto_prepare=auto_prepared)
        bw_recorded=_maybe_record_bandwidth(s,run_id,out)
        if bw_recorded is not None:
            st=update(run,bandwidth_ledger=bw_recorded)
        if st.get('lease_token') is not None:
            eff_release = (not _use_v2_cache(s)) if release_lease_on_finish is None else bool(release_lease_on_finish)
            if auto_prepared is not None and auto_prepared.get('status')=='prepared':
                # prepare_c04_session already renewed the lease to c04_running.
                pass
            elif eff_release:
                release_lease(_state_dir(s),lease_token=st['lease_token'],fencing_generation=st.get('fencing_generation'),run_id=run_id,reason='c03_finished_no_c04')
            else:
                # C03 publication is an intermediate milestone; keep lease active while C04 is pending.
                renew_lease(_state_dir(s),lease_token=st['lease_token'],fencing_generation=st.get('fencing_generation'),run_id=run_id,phase='c03_published_c04_pending')
        return st

def _resolve_dynamic_candidate(s,state,status):
    from dynamic_discovery import complete
    try:
        applied=complete(_state_dir(s),state['dynamic_candidate']['id'],run_id=state['run_id'],status=status,now_ms=now_ms())
    except (OSError,ValueError):
        return {'status':'queue_update_failed','publication_status_unchanged':True}
    return {'status':status if applied else 'claim_obsolete'}


def abort_run(s,run_id,*,reason='interrupted_by_owner',owner_override=False):
    """Safely terminate an interrupted research session and release its global lease."""
    run=run_dir(s,run_id);owner=run/'owner'
    with acq._file_lock(owner/'lifecycle.lock',timeout_s=120):
        st=read(state_path(run))
        rel=release_lease(_state_dir(s),lease_token=st.get('lease_token'),fencing_generation=st.get('fencing_generation'),run_id=run_id,reason=reason,owner_override=owner_override)
        st=update(run,status='aborted',aborted_ms=now_ms(),abort_reason=reason,lease_release=rel)
        if st.get('dynamic_candidate'):
            st=update(run,dynamic_queue_result=_resolve_dynamic_candidate(s,st,'pending_investigation'))
        return st

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--settings',default=str(DEFAULT_SETTINGS));sub=p.add_subparsers(dest='cmd',required=True)
    b=sub.add_parser('start');b.add_argument('--authorize-public-network',action='store_true',required=True)
    b.add_argument('--scope',choices=('complete','partial','targeted'))
    b.add_argument('--symbols',nargs='+')
    b.add_argument('--dynamic-candidate',help='Claim one local discovery candidate through normal research fencing and authorization')
    b.add_argument('--request-text',default='Perform fresh market research.')
    b.add_argument('--controlling-pid',type=int)
    b.add_argument('--owner-override',action='store_true')
    b.add_argument('--override-reason')
    b.add_argument('--min-fencing-generation',type=int)
    sub.add_parser('lease-status')
    sub.add_parser('dynamic-status',help='Read the bounded local opportunity queue')
    ab=sub.add_parser('abort');ab.add_argument('--run-id',required=True);ab.add_argument('--reason',default='aborted_owner');ab.add_argument('--owner-override',action='store_true')
    for name in ('attach','finish','status','revalidate','observe-published'):
        sp=sub.add_parser(name);sp.add_argument('--run-id',required=True)
        if name=='finish':
            sp.add_argument('--partial',action='store_true');sp.add_argument('--degraded',action='store_true')
            grp=sp.add_mutually_exclusive_group()
            grp.add_argument('--release-lease',action='store_true')
            grp.add_argument('--keep-lease-for-c04',action='store_true')
        if name in ('revalidate','observe-published'):
            sp.add_argument('--symbols',nargs='+',required=True);sp.add_argument('--lanes',nargs='+',choices=LANES);sp.add_argument('--depth',type=int);sp.add_argument('--authorize-public-network',action='store_true',required=True)
    a=p.parse_args();s=settings(a.settings)
    if a.cmd=='start':out=start(s,a.authorize_public_network,scope=a.scope,target_symbols=a.symbols,request_text=a.request_text,controlling_pid=a.controlling_pid,owner_override=a.owner_override,override_reason=a.override_reason,min_fencing_generation=a.min_fencing_generation,dynamic_candidate_id=a.dynamic_candidate)
    elif a.cmd=='lease-status':out=inspect_lease(_state_dir(s))
    elif a.cmd=='dynamic-status':
        from dynamic_discovery import read_queue
        queue=read_queue(_state_dir(s))
        out={'latest_scan':queue.get('last_scan'),'candidates':[c for c in queue['candidates'].values() if c['expires_ms']>now_ms()],'execution_authorized':False}
    elif a.cmd=='abort':out=abort_run(s,a.run_id,reason=a.reason,owner_override=a.owner_override)
    elif a.cmd=='attach':out=attach(s,a.run_id)
    elif a.cmd=='finish':
        rel_flag=True if a.release_lease else (False if a.keep_lease_for_c04 else None)
        out=finish(s,a.run_id,a.partial,a.degraded,release_lease_on_finish=rel_flag)
    elif a.cmd=='revalidate':out=revalidate(s,a.run_id,a.symbols,a.lanes,a.depth,a.authorize_public_network)
    elif a.cmd=='observe-published':out=observe_published(s,a.run_id,a.symbols,a.lanes,a.depth,a.authorize_public_network)
    else:out=read(state_path(run_dir(s,a.run_id)))
    print(json.dumps(out,indent=2,ensure_ascii=False,allow_nan=False))
if __name__=='__main__':main()

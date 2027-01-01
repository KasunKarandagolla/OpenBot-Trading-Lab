"""Host-bound portable tool facade. Not an OpenBot registration or MCP server.
The developer binds owner-authorized paths/registry/clock at construction, then
exposes only allowlisted methods. Agent cannot choose filesystem roots or clocks.
"""
import copy
import json
import os
import re
import time
import uuid
from pathlib import Path
from c04_context import EvidenceReader, prepare, candidate, report, sha256, _case_path, permitted_evidence_scope
from c04_economics import geometry, carry_sensitivity, settlements_for_horizon, reference_friction, adjusted_geometry, evaluate_scenarios_batch, bps_to_pct, pct_to_bps
from c04_diagnostics import count_claim, watermark_relation
from c04_handover import validate_draft, compact_receipt
from c04_projection import project
from c04_tool_schema import normalize, SCHEMAS
from c04_visual_receipts import store_chart_receipt, store_microstructure_receipt, verify_record, verified_neutral_sidecar
from c03_dossier import assess_handoff_freshness
from c03_evidence import ResultStore, digest as _digest, write_json as _write_json
from shared_evidence import timing as _ev_timing
from visual_worker import build_neutral_c1_packet, record_c2_adjudication


def _resolve_live_source_type(tool, extra_prov=None):
    """Map real live acquisition origin to authoritative `source_type`. Never fabricates provenance."""
    if isinstance(extra_prov, dict):
        explicit = extra_prov.get('source_type')
        if isinstance(explicit, str) and explicit.strip() and explicit.strip() != 'unknown':
            return explicit.strip()
    if isinstance(tool, str) and tool.strip() and tool.strip() != 'unknown':
        return tool.strip()
    raise ValueError(f'cannot determine authoritative source_type for live evidence tool={tool!r}')


def _load_or_fetch_funding_info(native_client, symbol, *, cache_path=None, ttl_s=12 * 3600, now_ms=None, clock=None):
    """Reuse shared funding_info_cache.json (12h TTL) before hitting /fapi/v1/fundingInfo (WP4.2)."""
    from comp01_core import funding_info_snapshot, funding_interval_hours
    if clock is None:
        clock = (lambda: int(time.time() * 1000)) if now_ms is None else (lambda: int(now_ms))
    now = clock()
    cp = Path(cache_path) if cache_path else None
    if cp is not None:
        try:
            import market_cache as _mc
            cached = _mc.read_cached_json_with_ttl(cp, ttl_s=int(ttl_s), now_ms=now)
            if isinstance(cached, dict) and isinstance(cached.get('payload'), dict):
                fi_map = cached['payload'].get('funding_info') if isinstance(cached['payload'].get('funding_info'), dict) else cached['payload']
                hrs = fi_map.get(symbol)
                return {
                    'funding_interval_hours': funding_interval_hours(hrs),
                    'from_cache': True,
                    'retrieved_ms': cached.get('fetched_ms') or now,
                }
        except Exception:
            pass
    if native_client is None:
        return {'funding_interval_hours': None, 'from_cache': False, 'retrieved_ms': None}
    try:
        fi_raw = native_client.get('/fapi/v1/fundingInfo', {}, tag='c04_funding_info')
        finfo_ms = clock()
        fi_map = funding_info_snapshot(fi_raw)
        if fi_map is not None:
            if cp is not None:
                try:
                    import market_cache as _mc
                    _mc.write_cached_json(
                        cp, {'funding_info': fi_map}, fetched_ms=finfo_ms, ttl_s=int(ttl_s),
                        source='binance_fapi_fundingInfo', cache_key='funding_info',
                    )
                except Exception:
                    pass
            return {
                'funding_interval_hours': fi_map.get(symbol),
                'from_cache': False,
                'retrieved_ms': finfo_ms,
            }
    except Exception:
        pass
    return {'funding_interval_hours': None, 'from_cache': False, 'retrieved_ms': None}


def _compact_v4_card(card):
    """Compact summary view of a Collector V4 card (strips duplicated shard interval/gap arrays).

    Preserves all metrics, coverage counts, gap summaries, shard health, timing, and proof hashes.
    Full arrays remain retrievable via `detail=True` or `artifact(handle_id, full=True)`.
    """
    if not isinstance(card, dict):
        return card
    skip = {'levels', 'cvd', 'proof', 'coverage_intervals', 'gaps'}
    out = {k: v for k, v in card.items() if k not in skip}
    ivs = card.get('coverage_intervals')
    if isinstance(ivs, list):
        starts = [i.get('start_ms') for i in ivs if isinstance(i, dict) and type(i.get('start_ms')) is int]
        ends = [i.get('end_ms') for i in ivs if isinstance(i, dict) and type(i.get('end_ms')) is int]
        statuses = {}
        for i in ivs:
            if isinstance(i, dict):
                st = str(i.get('status') or 'unknown')
                statuses[st] = statuses.get(st, 0) + 1
        out['coverage_summary'] = {
            'interval_count': len(ivs),
            'covered_start_ms': min(starts) if starts else None,
            'covered_end_ms': max(ends) if ends else None,
            'statuses': statuses,
        }
    gaps = card.get('gaps')
    if isinstance(gaps, list):
        unres = 0
        res_cnt = 0
        reasons = {}
        g_starts = []
        g_ends = []
        for g in gaps:
            if not isinstance(g, dict):
                continue
            if g.get('resolved'):
                res_cnt += 1
            else:
                unres += 1
            r = str(g.get('reason') or 'unknown')
            reasons[r] = reasons.get(r, 0) + 1
            if type(g.get('start_ms')) is int:
                g_starts.append(g['start_ms'])
            if type(g.get('end_ms')) is int:
                g_ends.append(g['end_ms'])
        out['gap_summary'] = {
            'total_gaps': len(gaps),
            'unresolved_gaps': unres,
            'resolved_gaps': res_cnt,
            'reasons': reasons,
            'earliest_start_ms': min(g_starts) if g_starts else None,
            'latest_end_ms': max(g_ends) if g_ends else None,
        }
    return out


class C04Workspace:
    def __init__(self,case_root,*,run_id,cutoff_ms,handover_sha256,decision_ms,reader=None,snapshot=None,chart_dir=None,authorized_handles=(),direct_image_transport_verified=False,require_two_book=False,release_version=None,native_client=None,collector_v4_path=None,live_output_dir=None,live_clock=None,clock_mode=None,config_path=None,prior_revisions_by_id=None,oi_cache_path=None,oi_cache=None):
        if type(require_two_book) is not bool:raise ValueError('require_two_book must be boolean (owner-bound)')
        self.require_two_book=require_two_book;self.release_version=release_version
        self.prior_revisions_by_id=dict(prior_revisions_by_id) if prior_revisions_by_id else None
        if type(decision_ms) is not int or decision_ms<cutoff_ms:raise ValueError('invalid bound decision clock')
        if reader is not None and reader.decision_ms!=decision_ms:raise ValueError('reader clock mismatch')
        if snapshot is not None and (snapshot.run_id!=run_id or snapshot.cutoff!=cutoff_ms):raise ValueError('snapshot identity mismatch')
        self.case_root=Path(case_root).resolve();self.reader=reader;self.snapshot=snapshot
        self.chart_dir=Path(chart_dir).resolve() if chart_dir is not None else None
        if self.chart_dir is not None and (self.chart_dir==self.case_root or self.case_root in self.chart_dir.parents):raise ValueError('chart output must be outside inherited case')
        self.anchor_cutoff_ms=cutoff_ms
        self.initial_decision_ms=decision_ms
        self.effective_decision_ms=decision_ms
        self.decision_ms=decision_ms
        self.direct_image_transport_verified=bool(direct_image_transport_verified)
        self.context=prepare(self.case_root,reader=reader,expected_run_id=run_id,expected_cutoff_ms=cutoff_ms,expected_handover_sha256=handover_sha256)
        self.native_client=native_client
        self.collector_v4_path=Path(collector_v4_path).resolve() if collector_v4_path is not None else None
        self.oi_cache=oi_cache
        _oi_p=oi_cache_path or os.environ.get('JACKAL_OI_CACHE_DB')
        self.oi_cache_path=Path(_oi_p).resolve() if _oi_p else None
        if self.oi_cache is None and self.oi_cache_path is not None:
            try:
                from oi_cache import OiCache
                self.oi_cache=OiCache(self.oi_cache_path)
            except Exception:
                self.oi_cache=None
        self.live_clock=live_clock if callable(live_clock) else (lambda:int(time.time()*1000))
        self.live_output_dir=Path(live_output_dir).resolve() if live_output_dir is not None else None
        if self.live_output_dir is not None and (self.live_output_dir==self.case_root or self.case_root in self.live_output_dir.parents):
            raise ValueError('live_output_dir must be outside inherited case')
        self._config_path=Path(config_path).resolve() if config_path is not None else (
            (self.live_output_dir.parent/'c04_config.json') if (self.live_output_dir is not None and (self.live_output_dir.parent/'c04_config.json').is_file()) else None
        )
        eff_cm=clock_mode
        if eff_cm is None and self._config_path is not None and self._config_path.is_file():
            try:
                _cfg_obj=json.loads(self._config_path.read_text(encoding='utf-8-sig'))
                if isinstance(_cfg_obj,dict) and _cfg_obj.get('run_id')==run_id and _cfg_obj.get('cutoff_ms')==cutoff_ms:
                    eff_cm=_cfg_obj.get('clock_mode')
                    if type(_cfg_obj.get('initial_decision_ms')) is int:
                        self.initial_decision_ms=_cfg_obj['initial_decision_ms']
            except (OSError,ValueError,TypeError):
                pass
        if eff_cm is None:
            eff_cm='historical_fixed'
        if eff_cm not in ('live_advancing','historical_fixed'):
            raise ValueError(f'invalid clock_mode: {eff_cm!r}')
        self.clock_mode=eff_cm
        self.live_archive_run_id=re.sub(r'[^A-Za-z0-9_.-]+','-',f'c04live-{run_id}')[:80]
        self.live_registry={}
        self.live_registry_recovery=None
        self._live_reg_path=(self.live_output_dir/'live_evidence_registry.json') if self.live_output_dir is not None else None
        self._live_reg_lock=(self.live_output_dir/'live_evidence_registry.lock') if self.live_output_dir is not None else None
        self._live_store=(ResultStore(self.live_output_dir/self.live_archive_run_id/'results') if self.live_output_dir is not None else None)
        if self._live_reg_path is not None:
            self._load_or_recover_live_registry()
        self.authorized_handles=tuple(dict.fromkeys(list(authorized_handles or ())+list(self.live_registry.keys())))
        self.permitted_handles=permitted_evidence_scope(self.context,reader=self.reader,authorized_handles=self.authorized_handles)

    def _load_or_recover_live_registry(self):
        import c03_acquisition as _acq
        if self._live_reg_path is None:
            return
        needs_recover=False
        loaded=None
        if self._live_reg_path.is_file():
            try:
                raw=json.loads(self._live_reg_path.read_text(encoding='utf-8'))
                if isinstance(raw,dict):
                    loaded=dict(raw)
                else:
                    needs_recover=True
            except (OSError,ValueError,TypeError) as exc:
                self.live_registry_recovery={'status':'corrupt_rebuilt','error':f'{type(exc).__name__}: {exc}'[:200]}
                needs_recover=True
        elif self._live_store is not None and self._live_store.root.is_dir() and any(self._live_store.root.glob('*.json')):
            needs_recover=True
            self.live_registry_recovery={'status':'missing_rebuilt'}
        if needs_recover:
            self.live_output_dir.mkdir(parents=True,exist_ok=True)
            with _acq._file_lock(self._live_reg_lock,timeout_s=30):
                rebuilt=self.recover_live_registry()
            loaded=rebuilt
        if loaded:
            self.live_registry=dict(loaded)
            if self.reader is None:
                self.reader=EvidenceReader({},self.live_output_dir,self.decision_ms)
            for _h,_e in self.live_registry.items():
                self.reader.register_live(_h,_e,self.live_output_dir)

    def recover_live_registry(self):
        """Rebuild live_evidence_registry.json from immutable live_results/*.json artifacts."""
        if self._live_store is None or self.live_output_dir is None:
            return {}
        cutoff=self.context['source_cutoff_ms']
        rebuilt={}
        skipped=0
        if self._live_store.root.is_dir():
            for fp in sorted(self._live_store.root.glob('*.json')):
                h=fp.stem
                if not re.fullmatch(r'[a-f0-9]{32}',h):
                    continue
                try:
                    data=json.loads(fp.read_text(encoding='utf-8-sig'))
                    if not isinstance(data,dict) or data.get('handle')!=h:
                        skipped+=1;continue
                    prov=data.get('provenance') or {}
                    obs=prov.get('observed_ms') if type(prov.get('observed_ms')) is int else cutoff
                    avail=prov.get('available_ms') if type(prov.get('available_ms')) is int else prov.get('retrieved_ms')
                    if type(avail) is not int:
                        avail=int(fp.stat().st_mtime*1000)
                    in_window=(avail<=self.decision_ms and obs<=self.decision_ms)
                    rows=data.get('rows') or []
                    has_eval=any(isinstance(r,dict) and r.get('status') in ('evaluated','ok','complete','complete_reconciled','measured','observed','valid') for r in rows)
                    tool=prov.get('tool') or 'unknown'
                    source_type=(
                        prov.get('source_type')
                        if isinstance(prov.get('source_type'),str) and prov.get('source_type').strip() and prov.get('source_type')!='unknown'
                        else (tool if isinstance(tool,str) and tool.strip() and tool!='unknown' else None)
                    )
                    _bad_q=frozenset(('unknown','partial','missing','stale','evicted','unavailable','quarantined','invalid'))
                    if tool=='collector_cards':
                        is_v4_auth=(
                            prov.get('source_class')=='collector_v4_wal'
                            and prov.get('lane') in ('profile','daily')
                            and bool(rows)
                            and all(
                                isinstance(r,dict)
                                and r.get('status')=='evaluated'
                                and r.get('quality') not in _bad_q
                                and r.get('availability_known') is True
                                and type(r.get('availability_ms')) is int
                                for r in rows
                            )
                        )
                        is_v4_supp=not is_v4_auth
                    else:
                        is_v4_supp=False
                    elig=('post_decision_unavailable' if not in_window else ('collector_supporting_only' if is_v4_supp else 'eligible_authoritative'))
                    rebuilt_entry={
                        'archive_run_id':self.live_archive_run_id,
                        'source_path':f'results/{h}.json',
                        'sha256':_digest(fp),
                        'cutoff_ms':cutoff,
                        'observed_ms':max(cutoff,obs) if in_window else obs,
                        'live_observed_ms':prov.get('live_observed_ms'),
                        'available_ms':avail,
                        'retrieved_ms':avail,
                        'status':'evaluated' if has_eval else 'unavailable',
                        'eligibility':elig,
                        'tool':tool,
                        'dependencies':list(prov.get('dependencies') or ()),
                    }
                    if source_type is not None:
                        rebuilt_entry['source_type']=source_type
                    rebuilt[h]=rebuilt_entry
                except (OSError,ValueError,TypeError):
                    skipped+=1
        _write_json(self._live_reg_path,rebuilt)
        self.live_registry=dict(rebuilt)
        if self.live_registry_recovery is None:
            self.live_registry_recovery={'status':'rebuilt'}
        self.live_registry_recovery.update(recovered_handles=len(rebuilt),skipped_files=skipped)
        return rebuilt

    def _now_ms(self):
        return int(self.live_clock())

    def _eff_as_of(self, as_of_ms):
        if as_of_ms is None:
            return self.decision_ms
        if type(as_of_ms) is not int or as_of_ms < 0:
            raise ValueError('as_of_ms must be nonnegative integer')
        if as_of_ms > self.decision_ms:
            raise ValueError('as_of_ms cannot exceed bound decision_ms')
        return as_of_ms

    def _advance_effective_decision_ms(self, target_ms):
        """Monotonically advance effective_decision_ms in live_advancing mode only."""
        if self.clock_mode != 'live_advancing':
            raise ValueError('cannot advance decision clock outside live_advancing mode')
        if type(target_ms) is not int or target_ms < self.effective_decision_ms:
            return self.effective_decision_ms
        prev = self.effective_decision_ms
        self.effective_decision_ms = target_ms
        self.decision_ms = target_ms
        if self.reader is not None:
            self.reader.decision_ms = target_ms
            self.reader.cache.clear()
        if self._config_path is not None and self._config_path.is_file():
            try:
                import comp01_core as _core
                from c03_acquisition import _file_lock
                lock_path = self._config_path.with_suffix('.clock.lock')
                with _file_lock(lock_path):
                    cfg_obj = json.loads(self._config_path.read_text(encoding='utf-8-sig'))
                    if isinstance(cfg_obj, dict) and cfg_obj.get('clock_mode') == 'live_advancing':
                        cfg_obj.setdefault('initial_decision_ms', prev)
                        cfg_obj.setdefault('anchor_cutoff_ms', self.anchor_cutoff_ms)
                        cfg_obj['decision_ms'] = max(int(cfg_obj.get('decision_ms', prev)), target_ms)
                        cfg_obj['effective_decision_ms'] = cfg_obj['decision_ms']
                        tmp = self._config_path.with_name(f'.{uuid.uuid4().hex[:12]}.tmp')
                        try:
                            with tmp.open('x', encoding='utf-8', newline='\n') as fh:
                                fh.write(json.dumps(cfg_obj, indent=2, ensure_ascii=False, allow_nan=False) + '\n')
                                fh.flush()
                                import os as _os
                                _os.fsync(fh.fileno())
                            _core.atomic_replace_with_retry(tmp, self._config_path)
                        finally:
                            tmp.unlink(missing_ok=True)
            except (OSError, ValueError, TypeError):
                pass
        return self.effective_decision_ms

    def _register_live_artifact(self, rows, tool, *, symbol=None, lane=None, observed_ms=None, available_ms=None, authoritative=True, dependencies=(), extra_prov=None, allow_clock_advance=False):
        """Persist a fresh C04 observation through ResultStore + locked live_registry/EvidenceReader.

        Frozen comparative snapshots are never touched. Distinguishes:
        - anchor_cutoff_ms (original research cutoff)
        - observation_end_ms (market event / bar close timestamp)
        - available_ms (when evidence actually became available locally)
        - initial_decision_ms / effective_decision_ms (decision context boundary)
        In `historical_fixed` mode, `decision_ms` is strictly frozen and any
        evidence with `available_ms > decision_ms` is marked `post_decision_unavailable`.
        In `live_advancing` mode, genuinely available newer evidence (`obs <= avail <= wall_now`)
        advances `effective_decision_ms` monotonically into an updated decision context;
        genuinely future or clock-inconsistent evidence remains `post_decision_unavailable`.
        """
        import c03_acquisition as _acq
        if self._live_store is None or self.live_output_dir is None:
            raise ValueError('live_output_dir required to persist live C04 evidence')
        wall_now = int(self._now_ms())
        now = wall_now if available_ms is None else int(available_ms)
        obs = int(observed_ms) if observed_ms is not None else now
        cutoff = self.context['source_cutoff_ms']
        source_type = _resolve_live_source_type(tool, extra_prov)
        previous_decision_ms = self.effective_decision_ms
        clock_advanced = False
        if (
            allow_clock_advance
            and self.clock_mode == 'live_advancing'
            and now > self.effective_decision_ms
            and obs <= now
            and now <= wall_now
        ):
            self._advance_effective_decision_ms(now)
            clock_advanced = True
        in_window = (now <= self.decision_ms and obs <= self.decision_ms)
        deps = list(dict.fromkeys(d for d in (dependencies or ()) if isinstance(d, str)))
        eff_elig = (
            'eligible_authoritative' if (authoritative and in_window)
            else ('collector_supporting_only' if (not authoritative and in_window) else 'post_decision_unavailable')
        )
        tinfo = _ev_timing(obs, now, decision_ms=self.decision_ms, now_ms=wall_now)
        prov = {
            'tool': tool,
            'source_type': source_type,
            'run_id': self.live_archive_run_id,
            'source_run_id': self.context['source_run_id'],
            'cutoff_ms': cutoff,
            'anchor_cutoff_ms': self.anchor_cutoff_ms,
            'observed_ms': max(cutoff, obs) if in_window else obs,
            'observation_end_ms': obs,
            'live_observed_ms': obs if obs >= cutoff else None,
            'retrieved_ms': now,
            'available_ms': now,
            'initial_decision_ms': self.initial_decision_ms,
            'effective_decision_ms': self.effective_decision_ms,
            'previous_decision_ms': previous_decision_ms,
            'decision_context_advanced': clock_advanced,
            'clock_mode': self.clock_mode,
            'timing': tinfo,
            'dependencies': deps,
            'observation_timing': 'live_post_cutoff' if obs > cutoff else 'at_or_before_cutoff',
            **(extra_prov or {}),
        }
        if symbol is not None:
            prov['symbol'] = symbol
        if lane is not None:
            prov['lane'] = lane
        obj = self._live_store.put(rows, prov)
        h = obj['handle']
        art_path = self._live_store.root / f'{h}.json'
        has_eval = any(isinstance(r, dict) and r.get('status') in ('evaluated', 'ok', 'complete', 'complete_reconciled', 'measured', 'observed', 'valid') for r in rows)
        entry = {
            'archive_run_id': self.live_archive_run_id,
            'source_path': f'results/{h}.json',
            'sha256': _digest(art_path),
            'cutoff_ms': cutoff,
            'anchor_cutoff_ms': self.anchor_cutoff_ms,
            'observed_ms': max(cutoff, obs) if in_window else obs,
            'live_observed_ms': obs if obs >= cutoff else None,
            'available_ms': now,
            'retrieved_ms': now,
            'initial_decision_ms': self.initial_decision_ms,
            'effective_decision_ms': self.effective_decision_ms,
            'decision_context_advanced': clock_advanced,
            'clock_mode': self.clock_mode,
            'status': 'evaluated' if has_eval else 'unavailable',
            'eligibility': eff_elig,
            'tool': tool,
            'source_type': source_type,
            'dependencies': deps,
        }
        self.live_output_dir.mkdir(parents=True, exist_ok=True)
        with _acq._file_lock(self._live_reg_lock, timeout_s=30):
            if self._live_reg_path.is_file():
                try:
                    existing = json.loads(self._live_reg_path.read_text(encoding='utf-8'))
                    if isinstance(existing, dict):
                        self.live_registry.update(existing)
                except (OSError, ValueError, TypeError):
                    pass
            self.live_registry[h] = entry
            _write_json(self._live_reg_path, self.live_registry)
        if self.reader is None:
            self.reader = EvidenceReader({}, self.live_output_dir, self.decision_ms)
        self.reader.register_live(h, entry, self.live_output_dir)
        if h not in self.authorized_handles:
            self.authorized_handles = (*self.authorized_handles, h)
        self.permitted_handles = set(self.permitted_handles) | {h}
        return obj, entry, tinfo

    def capabilities(self):
        return {'mode':('live_and_frozen' if (self.native_client is not None or self.collector_v4_path is not None) else 'offline_draft_only'),
                'decision_ms':self.decision_ms,'initial_decision_ms':self.initial_decision_ms,'effective_decision_ms':self.effective_decision_ms,'anchor_cutoff_ms':self.anchor_cutoff_ms,'clock_mode':self.clock_mode,'source_run_id':self.context['source_run_id'],'require_two_book':self.require_two_book,'release_version':self.release_version,
                'methods':['capabilities','context','candidate','report','evidence_status','artifact','artifact_unqualified','geometry','carry','settlements','friction','adjusted','evaluate_scenarios_batch','bps_to_pct','pct_to_bps','count_claim','watermark','frozen_measures','frozen_measures_batch','frozen_microstructure','frozen_bars','frozen_chart','handoff_freshness','build_c1_packet','record_c2_adjudication','validate_draft','live_price_and_bars','live_positioning','live_l2_depth','live_v4_cards','live_v4_primitives'] + (['frozen_structure'] if getattr(self, 'structural_index_enabled', True) else []),
                'structural_index_enabled':getattr(self, 'structural_index_enabled', True),
                'exact_artifacts_available':self.reader is not None,'permitted_handle_count':len(self.permitted_handles),
                'frozen_bars_available':self.snapshot is not None,'local_render_available':self.snapshot is not None and self.chart_dir is not None,
                'live_native_enabled':self.native_client is not None,'live_v4_enabled':self.collector_v4_path is not None,
                'live_handle_count':len(self.live_registry),
                'direct_image_transport_verified':self.direct_image_transport_verified,'specialist_network_enabled':self.native_client is not None,'state_publication_enabled':False,'production_routable':False}
    def dispatch(self,method,args=None):
        a={} if args is None else args
        if not isinstance(a,dict):raise ValueError('arguments must be object')
        a=normalize(method,a)
        if method not in SCHEMAS:raise ValueError('unsupported C04 method')
        schema=SCHEMAS[method]
        if not set(schema['required'])<=set(a) or not set(a)<=set(schema['properties']):raise ValueError(f"{method}: required {schema['required']}; allowed {list(schema['properties'])}")
        def require(*names):
            if set(a)!=set(names):raise ValueError(f'expected arguments {names}')
        if method=='capabilities':require();return self.capabilities()
        if method=='context':
            want_full = (a.get('full') is True) or (a.get('compact') is False)
            req_fields = a.get('fields')
            if not want_full and not req_fields:
                ctx = self.context
                return {
                    'run_id': ctx.get('run_id'),
                    'cutoff_ms': ctx.get('cutoff_ms'),
                    'source_cutoff_ms': ctx.get('source_cutoff_ms'),
                    'handover_sha256': ctx.get('handover_sha256'),
                    'candidate_ids': [c.get('opportunity_id') for c in (ctx.get('candidates') or []) if isinstance(c, dict)],
                    'available_reports': sorted(k for k, v in (ctx.get('reports') or {}).items() if isinstance(v, dict) and v.get('available')),
                    'evidence_handle_count': len(ctx.get('evidence_status') or {}),
                    'compact': True,
                    'full_hint': 'Pass full=true (or compact=false, or fields=[...]) for full context payload.',
                }
            full_ctx = copy.deepcopy(self.context)
            if req_fields:
                return {k: full_ctx[k] for k in req_fields if k in full_ctx}
            return full_ctx
        if method=='candidate':
            require('opportunity_id')
            if sha256(_case_path(self.case_root,'c03_handover.json'))!=self.context['handover_sha256']:raise ValueError('bound handover changed')
            result = candidate(self.case_root,a['opportunity_id'])
            if self.snapshot is not None and getattr(self, 'structural_index_enabled', True):
                import structural_evidence as se
                symbol = result['item']['symbol']
                if re.fullmatch(r'[A-Z0-9]{2,30}', symbol):
                    structure = self.snapshot.structure(symbol, decision_ms=self.decision_ms)
                    if structure.get('lanes'):
                        result['structural_context'] = se.compact_symbol_structural_packet(
                            {'symbols': {symbol: structure['lanes']}, 'cutoff_ms': self.snapshot.cutoff}, symbol)
            return result
        if method=='report':
            require('name');name=a['name'];meta=self.context['reports'].get(name,{})
            if not meta.get('available') or sha256(_case_path(self.case_root,name))!=meta['sha256']:raise ValueError('bound report unavailable or changed')
            return report(self.case_root,name)
        if method in ('evidence_status','artifact','artifact_unqualified'):
            h=a['handle_id']
            # Exact unified host-authorized scope: context handles + authorized additions + transitive closure only.
            if h not in self.permitted_handles:raise ValueError('handle outside bound evidence scope')
            if method=='evidence_status':
                if self.reader: return copy.deepcopy(self.reader.inspect(h))
                return copy.deepcopy(self.context['evidence_status'].get(h,{'status':'artifact_not_supplied','eligible':False}))
            if self.reader is None:raise ValueError('exact evidence unavailable')
            opts={k:a[k] for k in ('symbol','fields','full') if k in a}
            if method=='artifact_unqualified':
                result=self.reader.artifact_unqualified(h)
                result['data']=project(result['data'],handle=h,meta=self.reader.inspect(h),**opts)
                return result
            return project(self.reader.artifact(h),handle=h,meta=self.reader.inspect(h),**opts)
        def _ws_evaluate_scenarios_batch(scenarios):
            enriched = []
            for sc in (scenarios or []):
                if isinstance(sc, dict) and sc.get('symbol') and self.snapshot is not None:
                    sc_copy = dict(sc)
                    if sc_copy.get('expiry_ms') is not None and sc_copy.get('pending_closed_bars') is not None:
                        sc_copy['decision_ms'] = self.decision_ms
                    if sc_copy.get('tick_size') is None and sc_copy.get('lot_size') is None and sc_copy.get('min_notional_usd') is None:
                        flt = self.snapshot.symbol_filters(sc_copy['symbol'])
                        sc_copy['tick_size'] = flt['tick_size']
                        sc_copy['lot_size'] = flt['lot_size']
                        sc_copy['min_notional_usd'] = flt['min_notional_usd']
                        sc_copy['filter_source'] = flt['filter_source']
                    enriched.append(sc_copy)
                else:
                    enriched.append(sc)
            return evaluate_scenarios_batch(enriched)
        funcs={'geometry':geometry,'carry':carry_sensitivity,'settlements':settlements_for_horizon,'friction':reference_friction,'adjusted':adjusted_geometry,'evaluate_scenarios_batch':_ws_evaluate_scenarios_batch,'bps_to_pct':bps_to_pct,'pct_to_bps':pct_to_bps,'count_claim':count_claim,'watermark':watermark_relation,'record_c2_adjudication':record_c2_adjudication}
        if method in funcs:return funcs[method](**a)
        if method=='build_c1_packet':
            chart_records=a.get('chart_records')
            if not isinstance(chart_records,list) or not chart_records:raise ValueError('chart_records required')
            if self.chart_dir is None:raise ValueError('bound chart directory unavailable')
            neutral_records = [
                verified_neutral_sidecar(self.chart_dir, rec)
                for rec in chart_records
            ]
            return build_neutral_c1_packet(**{**a, 'chart_records': neutral_records})
        if method=='frozen_measures_batch':
            requests=a['requests']
            if not isinstance(requests,list) or not 1<=len(requests)<=32:raise ValueError('batch must contain 1–32 requests')
            results=[]
            for req in requests:
                try: results.append({'request':req,'result':self.dispatch('frozen_measures',req)})
                except (ValueError,KeyError,TypeError) as exc:results.append({'request':req,'error':str(exc)})
            return {'results':results}
        if method=='handoff_freshness':
            return assess_handoff_freshness(self.context['source_cutoff_ms'],self.decision_ms,lane=a.get('lane','4h'),advisory_budget_ms=a.get('advisory_budget_ms'))
        if method in ('frozen_measures','frozen_microstructure','frozen_bars','frozen_structure','frozen_chart'):
            if self.snapshot is None:raise ValueError('frozen snapshot unavailable')
            if method=='frozen_measures':
                require('symbol','lane','bars')
                return self.snapshot.measures(a['symbol'],a['lane'],a['bars'])
            if method=='frozen_microstructure':
                if not {'symbol','lane'}<=set(a) or not set(a)<={'symbol','lane','bars'}:
                    raise ValueError("expected arguments ('symbol', 'lane') and optional 'bars'")
                return self.snapshot.microstructure(a['symbol'],a['lane'],a.get('bars'))
            if method=='frozen_bars':
                require('symbol','lane','bars')
                return {'run_id':self.snapshot.run_id,'cutoff_ms':self.snapshot.cutoff,'snapshot_sha256':self.snapshot.digest,'rows':self.snapshot.bars(a['symbol'],a['lane'],a['bars'])}
            if method=='frozen_structure':
                if not getattr(self, 'structural_index_enabled', True):
                    return {'status':'disabled','reason':'structural_index_enabled is false'}
                if 'symbol' not in a or not set(a)<={'symbol','lane','on_demand'}:
                    raise ValueError("expected arguments ('symbol',) and optional 'lane', 'on_demand'")
                return self.snapshot.structure(a['symbol'],a.get('lane'),on_demand=a.get('on_demand'), decision_ms=self.decision_ms)
            if not {'symbol','lane','bars'}<=set(a) or not set(a)<={'symbol','lane','bars','include_oi','include_approx_overlays','enhanced','profile_handle','flow_handle'}:
                raise ValueError("expected arguments ('symbol', 'lane', 'bars') and optional 'include_oi', 'include_approx_overlays', 'enhanced', 'profile_handle', 'flow_handle'")
            if self.chart_dir is None:raise ValueError('chart destination unavailable')
            output=self.chart_dir/(uuid.uuid4().hex+'.png')
            if type(a.get('include_oi',True)) is not bool:raise ValueError('include_oi must be boolean')
            if type(a.get('include_approx_overlays',True)) is not bool:raise ValueError('include_approx_overlays must be boolean')
            if type(a.get('enhanced',False)) is not bool:raise ValueError('enhanced must be boolean')
            profile_card = None
            flow_card = None
            cvd_series = None
            _auth_q = ('observed_contiguous','observed_contiguous_not_reconciled','complete','correction','verified_zero_trade')
            def _resolve_frozen_v4_card(hid, expected_lane):
                if not isinstance(hid, str) or not hid:
                    raise ValueError(f'{expected_lane}_handle must be a non-empty string')
                if hid not in self.permitted_handles:
                    raise ValueError(f'{expected_lane}_handle outside bound evidence scope')
                if self.reader is None:
                    raise ValueError('evidence reader unavailable')
                meta = self.reader.inspect(hid)
                if meta.get('status') == 'unresolved':
                    raise ValueError(f'{expected_lane}_handle unresolved')
                # EvidenceReader returns the checked ResultStore envelope, not raw rows;
                # lane/end are nested under provenance.arguments in real C03 artifacts.
                envelope = self.reader.artifact_unqualified(hid).get('data')
                if not isinstance(envelope, dict):
                    raise ValueError(f'{expected_lane}_handle payload malformed')
                prov = envelope.get('provenance') or {}
                args = prov.get('arguments') or {}
                if prov.get('tool') != 'collector_cards':
                    raise ValueError(f'{expected_lane}_handle must reference a collector_cards artifact')
                if args.get('lane') != expected_lane:
                    raise ValueError(f'{expected_lane}_handle lane mismatch: got {args.get("lane")!r}')
                cutoff_ms = self.snapshot.cutoff
                if prov.get('cutoff_ms') != cutoff_ms or type(args.get('end_ms')) is not int or args['end_ms'] > cutoff_ms:
                    raise ValueError(f'{expected_lane}_handle end_ms or source cutoff exceeds frozen cutoff or is unbound')
                # Artifact creation/retrieval may follow the market cutoff; the *source card*
                # still must have been observable at cutoff and artifact available by C04 decision.
                decision = getattr(self, 'decision_ms', getattr(self.reader, 'decision_ms', cutoff_ms))
                for field in ('observed_ms', 'available_ms'):
                    if type(meta.get(field)) is int and meta[field] > decision:
                        raise ValueError(f'{expected_lane}_handle artifact {field} exceeds decision')
                rows = envelope.get('rows')
                if not isinstance(rows, list):
                    raise ValueError(f'{expected_lane}_handle payload malformed')
                card = next((r for r in rows if isinstance(r, dict) and r.get('symbol') == a['symbol']), None)
                if card is None:
                    raise ValueError(f'{expected_lane}_handle does not contain symbol {a["symbol"]}')
                if card.get('lane') and card.get('lane') != expected_lane:
                    raise ValueError(f'{expected_lane}_handle card lane mismatch')
                if card.get('availability_known') is not True or type(card.get('availability_ms')) is not int or card['availability_ms'] > cutoff_ms:
                    raise ValueError(f'{expected_lane}_handle card availability exceeds or is unknown at frozen cutoff')
                if type(card.get('observation_end_ms')) is int and card['observation_end_ms'] > cutoff_ms:
                    raise ValueError(f'{expected_lane}_handle card observation_end_ms exceeds frozen cutoff')
                if card.get('per_symbol_eligibility') == 'post_decision_unavailable':
                    raise ValueError(f'{expected_lane}_handle card is post_decision_unavailable')
                if card.get('status') != 'evaluated' or card.get('quality') not in _auth_q:
                    raise ValueError(f'{expected_lane}_handle card is unqualified (status={card.get("status")!r}, quality={card.get("quality")!r})')
                if expected_lane == 'profile' and card.get('levels') and card.get('profile_available'):
                    card = {**card, 'profile': {**(card.get('profile') or {}), 'levels': card['levels']}}
                return card
            chosen = {}
            for kind in ('profile', 'flow'):
                handle = a.get(kind + '_handle')
                if handle is not None:
                    chosen[kind] = (handle, _resolve_frozen_v4_card(handle, kind))
                    continue
                if not a.get('enhanced') or self.reader is None:
                    continue
                refs = set()
                for item in getattr(self, 'context', {}).get('candidates', []):
                    if item.get('symbol') == a['symbol']:
                        refs.update(item.get('evidence_handles') or [])
                        refs.update(item.get('supporting_handles') or [])
                # Only inherited permitted registry entries of the correct source type.
                for h in sorted(refs & self.permitted_handles):
                    if (getattr(self.reader, 'registry', {}).get(h) or {}).get('source_type') != 'collector_cards':
                        continue
                    try:
                        card = _resolve_frozen_v4_card(h, kind)
                    except (ValueError, KeyError, OSError, TypeError):
                        continue
                    if kind == 'profile' and not card.get('levels'):
                        continue
                    old = chosen.get(kind)
                    if old is None or card.get('observation_end_ms', 0) > old[1].get('observation_end_ms', 0):
                        chosen[kind] = (h, card)
            profile_card = chosen.get('profile', (None, None))[1]
            flow_card = chosen.get('flow', (None, None))[1]
            if flow_card and isinstance(flow_card.get('cvd'), list):
                cvd_series = flow_card['cvd']
            result=self.snapshot.chart(a['symbol'],a['lane'],output,a['bars'],include_oi=a.get('include_oi',True),include_approx_overlays=a.get('include_approx_overlays',True),enhanced=a.get('enhanced',False),profile_card=profile_card,flow_card=flow_card,cvd_series=cvd_series)
            result['frozen_v4_handles'] = {kind: pair[0] for kind, pair in chosen.items()}
            store_chart_receipt(self.chart_dir,result)
            if result.get('sidecar_path'):
                store_microstructure_receipt(self.chart_dir,result)
            return result
        if method=='live_price_and_bars':
            if self.native_client is None:raise ValueError('live_native_enabled is false in this C04 workspace')
            import comp01_core as _core
            import c03_acquisition as _acq
            sym=a['symbol']
            if not _acq.valid_symbol(sym):raise ValueError(f'invalid symbol: {sym}')
            lane=a.get('lane','15m')
            lim=int(a.get('limit',48))
            if not 1<=lim<=500:raise ValueError('limit must be 1..500')
            explicit_as_of = a.get('as_of_ms') is not None
            eff_as_of = self._eff_as_of(a.get('as_of_ms')) if explicit_as_of else (
                max(self.effective_decision_ms, self._now_ms()) if self.clock_mode == 'live_advancing' else self.decision_ms
            )
            raw=_core.fetch_klines(self.native_client,sym,lane,end_time=eff_as_of,limit=lim) if hasattr(_core,'fetch_klines') else self.native_client.get('/fapi/v1/klines',{'symbol':sym,'interval':lane,'endTime':eff_as_of,'limit':lim},tag=f'c04_{sym}_{lane}')
            bars_ret_ms=self._now_ms()
            parsed=[{'t':int(b[0]),'o':float(b[1]),'h':float(b[2]),'l':float(b[3]),'c':float(b[4]),'v':float(b[5]),'ct':int(b[6]),'qv':float(b[7]),'tb':float(b[9]),'tq':float(b[10])} for b in (raw or []) if isinstance(b,(list,tuple)) and len(b)>=11 and int(b[6])<=eff_as_of]
            ticker=None;ticker_ret_ms=None;ticker_obs_ms=None
            if a.get('include_ticker',True):
                try:
                    tk=self.native_client.get('/fapi/v1/ticker/price',{'symbol':sym},tag=f'c04_tk_{sym}')
                    ticker_ret_ms=self._now_ms()
                    if isinstance(tk,dict) and 'price' in tk:
                        ticker_obs_ms=tk.get('time') if type(tk.get('time')) is int else ticker_ret_ms
                        ticker={'price':float(tk['price']),'time':tk.get('time'),'retrieved_ms':ticker_ret_ms}
                except Exception:
                    ticker=None
            bars_obs_ms=max((b['ct'] for b in parsed),default=None)
            obs_candidates=[x for x in (bars_obs_ms,ticker_obs_ms) if type(x) is int]
            ret_candidates=[x for x in (bars_ret_ms,ticker_ret_ms) if type(x) is int]
            obs_ms=max(obs_candidates) if obs_candidates else bars_ret_ms
            avail_ms=max(ret_candidates) if ret_candidates else bars_ret_ms
            row={'symbol':sym,'lane':lane,'status':'evaluated' if parsed else 'unavailable','bars':parsed,'bar_count':len(parsed),'last_close_ms':parsed[-1]['ct'] if parsed else None,'last_close':parsed[-1]['c'] if parsed else None,'bars_retrieved_ms':bars_ret_ms,'ticker':ticker}
            obj,entry,tinfo=self._register_live_artifact([row],'live_price_and_bars',symbol=sym,lane=lane,observed_ms=obs_ms,available_ms=avail_ms,extra_prov={'as_of_ms':eff_as_of,'bars_observed_ms':bars_obs_ms,'ticker_observed_ms':ticker_obs_ms,'bars_retrieved_ms':bars_ret_ms,'ticker_retrieved_ms':ticker_ret_ms},allow_clock_advance=(not explicit_as_of))
            return {'handle':obj['handle'],'eligibility':entry['eligibility'],'coverage':obj['coverage'],'timing':tinfo,'row':row}
        if method=='live_positioning':
            if self.native_client is None:raise ValueError('live_native_enabled is false in this C04 workspace')
            import c03_acquisition as _acq
            sym=a['symbol']
            if not _acq.valid_symbol(sym):raise ValueError(f'invalid symbol: {sym}')
            kind=a.get('kind','oi')
            explicit_as_of=a.get('as_of_ms') is not None
            eff_as_of=self._eff_as_of(a.get('as_of_ms')) if explicit_as_of else (
                max(self.effective_decision_ms, self._now_ms()) if self.clock_mode == 'live_advancing' else self.decision_ms
            )
            period=a.get('period')
            lim=int(a.get('limit',48))
            rec=_acq.positioning(self.native_client,sym,kind,eff_as_of,limit=lim,period=period,start_ms=a.get('start_ms'),clock_ms=self._now_ms,oi_cache=self.oi_cache)
            obs_ms=(rec.get('timing') or {}).get('observation_end_ms') or rec.get('retrieved_ms') or self._now_ms()
            # Optionally pair indicative premiumIndex + fundingInfo cadence so _reconcile_funding succeeds directly.
            snap=None;settled=None
            snap_avails=[rec.get('retrieved_ms')] if type(rec.get('retrieved_ms')) is int else []
            if kind=='funding' or a.get('include_snapshot'):
                prem=None;finfo=None;prem_ms=None;finfo_ms=None
                try:
                    p_raw=self.native_client.get('/fapi/v1/premiumIndex',{'symbol':sym},tag=f'c04_prem_{sym}')
                    prem_ms=self._now_ms()
                    if isinstance(p_raw,dict):prem=p_raw
                except Exception:prem=None
                fi_cache = getattr(self, 'funding_info_cache_path', None)
                fi_res = _load_or_fetch_funding_info(self.native_client, sym, cache_path=fi_cache, clock=self._now_ms)
                cad = fi_res.get('funding_interval_hours')
                finfo_ms = fi_res.get('retrieved_ms')
                for _t in (prem_ms,finfo_ms):
                    if type(_t) is int:snap_avails.append(_t)
                ind_pct=(float(prem['lastFundingRate'])*100.0) if (isinstance(prem,dict) and prem.get('lastFundingRate') is not None) else None
                snap_avail=max([t for t in (prem_ms,finfo_ms) if type(t) is int],default=None)
                snap={'cadence_verified':cad is not None,'funding_interval_hours':cad,'funding_info_from_cache':bool(fi_res.get('from_cache')),'indicative_funding_rate_pct':ind_pct,'rateType':'indicative_last_funding_rate' if ind_pct is not None else None,'retrieved_ms':snap_avail}
                if kind=='funding':
                    settled={'status':'evaluated' if rec['rows'] else 'unavailable','rows':[{'symbol':sym,'observation':r} for r in rec['rows']]}
            combined_avail=max(snap_avails) if snap_avails else self._now_ms()
            tool_name='targeted_positioning' if (snap is not None and kind=='funding') else 'positioning_raw'
            row={'symbol':sym,'kind':kind,'period':period,'status':'evaluated' if rec['rows'] else 'unavailable','rows':rec['rows'],'received':rec['received'],'as_of_ms':eff_as_of,'retrieved_from_cache':rec.get('retrieved_from_cache',False),'freshness_basis':'evaluated_relative_to_as_of_ms_not_source_cutoff'}
            if snap is not None:row['indicative_snapshot']=snap
            if settled is not None:row['settled_funding']=settled
            obj,entry,tinfo=self._register_live_artifact([row],tool_name,symbol=sym,lane=period,observed_ms=obs_ms,available_ms=combined_avail,extra_prov={'kind':kind,'as_of_ms':eff_as_of,'period':period,'funding_snapshot_available_ms':(snap or {}).get('retrieved_ms')},allow_clock_advance=(not explicit_as_of))
            return {'handle':obj['handle'],'eligibility':entry['eligibility'],'coverage':obj['coverage'],'timing':tinfo,'row':row}
        if method=='live_l2_depth':
            if self.native_client is None:raise ValueError('live_native_enabled is false in this C04 workspace')
            import c03_acquisition as _acq
            sym=a['symbol']
            tiers=tuple(float(x) for x in (a.get('notionals_usd') if a.get('notionals_usd') is not None else (10000.0,100000.0)))
            res=_acq.native_l2_depth_snapshot(self.native_client,sym,limit=int(a.get('limit',100)),notionals_usd=tiers,operating_size_usd=float(a['operating_size_usd']) if a.get('operating_size_usd') is not None else None,cutoff_ms=self.context['source_cutoff_ms'],clock=lambda:self._now_ms()/1000)
            obs_ms=res.get('observed_ms') or self._now_ms()
            row=dict(res,depth_status=res.get('status'),status='evaluated' if res.get('status')=='measured' else ('invalid' if res.get('status')=='invalid' else 'unavailable'))
            obj,entry,tinfo=self._register_live_artifact([row],'native_l2_depth',symbol=sym,observed_ms=obs_ms,available_ms=obs_ms,extra_prov={'limit':int(a.get('limit',100))},allow_clock_advance=True)
            return {'handle':obj['handle'],'eligibility':entry['eligibility'],'coverage':obj['coverage'],'timing':tinfo,'row':row}
        if method=='live_v4_cards':
            if self.collector_v4_path is None:raise ValueError('collector_v4_path is not configured in this C04 workspace')
            from collector_v4 import CollectorV4Reader
            syms=list(a['symbols']);lane=a.get('lane','profile')
            full_detail=bool(a.get('detail',False))
            explicit_as_of=a.get('as_of_ms') is not None
            eff_as_of=self._eff_as_of(a.get('as_of_ms')) if explicit_as_of else (
                max(self.effective_decision_ms, self._now_ms()) if self.clock_mode == 'live_advancing' else self.decision_ms
            )
            reader = CollectorV4Reader(self.collector_v4_path, clock_ms=self._now_ms)
            cards=[dict(c) for c in reader.summarize_window(scope=syms,lane=lane,start_ms=int(a['start_ms']),end_ms=int(a['end_ms']),cutoff_ms=eff_as_of,detail=full_detail,now_ms=eff_as_of)]
            obs_ms=max((c.get('observation_end_ms') for c in cards if type(c.get('observation_end_ms')) is int),default=int(a['end_ms']))
            avails=[c.get('availability_ms') for c in cards if type(c.get('availability_ms')) is int]
            all_avail_known=bool(cards) and all(c.get('availability_known') is True and type(c.get('availability_ms')) is int for c in cards)
            avail_ms=max(avails) if all_avail_known else self._now_ms()
            # Receipt time and query time serve different purposes. The live
            # decision must cover the actual local materialization of every card.
            retrieved = max((c['retrieved_ms'] for c in cards if type(c.get('retrieved_ms')) is int), default=avail_ms)
            avail_ms = max(avail_ms, retrieved)
            advancing = not explicit_as_of and self.clock_mode == 'live_advancing'
            retrieval_cutoff = self._now_ms() if advancing else eff_as_of
            _auth_qualities=('observed_contiguous','observed_contiguous_not_reconciled','complete','correction','verified_zero_trade')
            # Compute isolated per-symbol eligibility so one partial/unverified symbol
            # never conceals or taints another qualified symbol's metadata (F-24).
            symbol_eligibility={}
            qualified_symbols=[]
            tainted_symbols=[]
            for c in cards:
                csym=str(c.get('symbol') or '')
                c_ak=c.get('availability_known') is True and type(c.get('availability_ms')) is int
                c_ok=c.get('status')=='evaluated' and c.get('quality') in _auth_qualities
                c_ret=c.get('retrieved_ms') if type(c.get('retrieved_ms')) is int else c.get('availability_ms')
                c_post=bool(c_ak and ((type(c_ret) is int and c_ret > retrieval_cutoff) or c['availability_ms'] > eff_as_of))
                if lane in ('profile','daily') and c_ok and c_ak and not c_post:
                    sel='eligible_authoritative'
                    if csym:
                        qualified_symbols.append(csym)
                elif c_post:
                    sel='post_decision_unavailable'
                    if csym:
                        tainted_symbols.append(csym)
                else:
                    sel='collector_supporting_only'
                    if csym and not (c_ok and c_ak):
                        tainted_symbols.append(csym)
                c['per_symbol_eligibility']=sel
                if csym:
                    symbol_eligibility[csym]=sel
            is_auth = bool(cards) and all(c['per_symbol_eligibility'] == 'eligible_authoritative' for c in cards)
            obj,entry,tinfo=self._register_live_artifact(cards,'collector_cards',lane=lane,observed_ms=obs_ms,available_ms=avail_ms,authoritative=is_auth,extra_prov={'start_ms':int(a['start_ms']),'end_ms':int(a['end_ms']),'as_of_ms':eff_as_of,'source_class':'collector_v4_wal','availability_known':all_avail_known,'symbol_eligibility':symbol_eligibility,'qualified_symbols':qualified_symbols,'tainted_symbols':tainted_symbols},allow_clock_advance=(not explicit_as_of))
            if full_detail:
                preview=[{k:v for k,v in c.items() if k not in ('levels','cvd','proof','proof_first','proof_last')} for c in cards[:16]]
                return {'handle':obj['handle'],'eligibility':entry['eligibility'],'symbol_eligibility':symbol_eligibility,'qualified_symbols':qualified_symbols,'tainted_symbols':tainted_symbols,'coverage':obj['coverage'],'timing':tinfo,'detail':'full','preview':preview}
            preview=[_compact_v4_card(c) for c in cards[:16]]
            return {
                'handle':obj['handle'],
                'eligibility':entry['eligibility'],
                'symbol_eligibility':symbol_eligibility,
                'qualified_symbols':qualified_symbols,
                'tainted_symbols':tainted_symbols,
                'coverage':obj['coverage'],
                'timing':tinfo,
                'detail':'compact',
                'detail_hint':'Pass detail=true (or call artifact with full=true) for full coverage_intervals, gaps, proof, cvd, and levels.',
                'preview':preview,
            }
        if method=='live_v4_primitives':
            import analytical_microstructure as am
            op=a['op'];h=a.get('handle_id');sym=a.get('symbol')
            input_handles=list(dict.fromkeys(([h] if h else [])+list(a.get('handles') or ())+([a['oi_handle']] if a.get('oi_handle') else [])))
            def _load(hid):
                if hid not in self.permitted_handles:raise ValueError('handle outside bound evidence scope')
                if self.reader is None:raise ValueError('evidence reader unavailable')
                return self.reader.artifact_unqualified(hid)['data']
            def _lineage_finish(res):
                in_metas=[self.reader.inspect(hid) for hid in input_handles] if (self.reader and input_handles) else []
                in_avails=[m.get('available_ms') for m in in_metas if type(m.get('available_ms')) is int]
                in_obs=[m.get('observed_ms') for m in in_metas if type(m.get('observed_ms')) is int]
                all_elig=bool(in_metas) and all(m.get('eligible') for m in in_metas)
                max_avail=max(in_avails) if in_avails else self._now_ms()
                max_obs=max(in_obs) if in_obs else max_avail
                lin={'dependencies':input_handles,'all_inputs_eligible':all_elig,'input_availability_ms':max_avail,'eligible_at_decision':bool(all_elig and max_avail<=self.decision_ms)}
                out=dict(res,derived_lineage=lin)
                if a.get('persist') and self._live_store is not None:
                    row_out=dict(out,symbol=sym or 'MARKET',status='evaluated' if out.get('status')=='ok' else 'unavailable')
                    obj,entry,_t=self._register_live_artifact([row_out],'live_v4_primitives',symbol=sym,lane=a.get('lane'),observed_ms=max_obs,available_ms=max_avail,authoritative=all_elig,dependencies=input_handles,extra_prov={'op':op})
                    out['handle']=obj['handle'];out['eligibility']=entry['eligibility']
                return out
            if op=='flow_breadth':
                if not h:raise ValueError('flow_breadth requires handle_id')
                return _lineage_finish(am.v4_flow_breadth(_load(h).get('rows') or [],cohorts=a.get('cohorts'),decision_ms=self.decision_ms))
            if op=='window_facts':
                if not h or not sym:raise ValueError('window_facts requires handle_id and symbol')
                from opportunity_discovery import collector_window_facts
                cards=[r for r in (_load(h).get('rows') or []) if r.get('symbol')==sym]
                if len(cards)!=1:raise ValueError('window_facts requires one matching Collector V4 card')
                facts=collector_window_facts(cards[0], decision_ms=self.decision_ms)
                if facts['status']=='evaluated':
                    facts['status']='ok'
                return _lineage_finish(facts)
            if op=='delta_displacement':
                if not h or a.get('first_open') is None or a.get('last_close') is None:raise ValueError('delta_displacement requires handle_id, first_open, last_close')
                rows=_load(h).get('rows') or []
                card=next((r for r in rows if not sym or r.get('symbol')==sym),None)
                if card is None:raise ValueError('no matching card in handle')
                return _lineage_finish(am.v4_delta_displacement(card,a['first_open'],a['last_close'],decision_ms=self.decision_ms))
            if op=='poc_migration':
                if not a.get('handles'):raise ValueError('poc_migration requires handles list')
                profs=[r for hid in a['handles'] for r in (_load(hid).get('rows') or []) if not sym or r.get('symbol')==sym]
                return _lineage_finish(am.poc_migration_velocity(profs,decision_ms=self.decision_ms))
            if op in ('lvn_zones', 'footprint_imbalance', 'extreme_price_aggression'):
                if not h:raise ValueError(f'{op} requires handle_id')
                rows=_load(h).get('rows') or []
                selected=[r for r in rows if not sym or r.get('symbol')==sym]
                if len(selected) != 1:raise ValueError(f'{op} requires one matching profile card')
                card=selected[0]
                from opportunity_discovery import collector_window_facts
                facts=collector_window_facts(card, decision_ms=self.decision_ms)
                levels=card.get('levels')
                if facts['status'] != 'evaluated' or not facts.get('value') or not levels:
                    return _lineage_finish({'status':'insufficient','reason':'qualified detailed profile ladder required'})
                if op=='footprint_imbalance':
                    return _lineage_finish(am.v4_footprint_imbalance(levels, imbalance_ratio=a.get('imbalance_ratio', 3.0), card=card, decision_ms=self.decision_ms))
                if op=='extreme_price_aggression':
                    return _lineage_finish(am.v4_extreme_price_aggression(
                        levels, extreme_band_pct=a.get('extreme_band_pct', 0.15),
                        open_price=a.get('first_open', card.get('first_open_display')),
                        close_price=a.get('last_close', card.get('last_close_display')),
                        card=card, decision_ms=self.decision_ms,
                    ))
                return _lineage_finish(am.lvn_zones(levels, low_volume_fraction=a.get('low_volume_fraction',0.4), card=card, decision_ms=self.decision_ms))
            if op=='flow_persistence':
                handles=a.get('handles') or ([h] if h else [])
                if not sym or not 1 <= len(handles) <= 16 or len(set(handles)) != len(handles):
                    raise ValueError('flow_persistence requires symbol and one to 16 distinct flow-card handles')
                groups=[[r for r in (_load(hid).get('rows') or []) if r.get('symbol')==sym]
                        for hid in handles]
                if any(len(group) != 1 for group in groups):
                    return _lineage_finish({'status':'insufficient','reason':'one flow card per handle required'})
                return _lineage_finish(am.v4_flow_persistence(
                    [group[0] for group in groups], symbol=sym, decision_ms=self.decision_ms))
            if op=='developing_structure':
                if not sym:raise ValueError('developing_structure requires symbol')
                loaded = None
                load_err = None
                if h:
                    try:
                        loaded = _load(h)
                    except ValueError as exc:
                        if h not in self.permitted_handles or self.snapshot is None:
                            raise
                        load_err = str(exc)
                bars=None
                if loaded and (loaded.get('provenance') or {}).get('tool')=='live_price_and_bars':
                    row0=next((r for r in (loaded.get('rows') or []) if r.get('symbol')==sym),None)
                    if row0 and row0.get('bars'):bars=row0['bars']
                if bars is None:
                    if self.snapshot is None:raise ValueError('frozen snapshot or live_price_and_bars handle required for developing_structure')
                    req_recent=int(a['recent_bars']) if a.get('recent_bars') is not None else 8
                    fetch_bars=max(32, req_recent * 4)
                    bars=self.snapshot.bars(sym,a.get('lane','15m'),fetch_bars)
                    cut=self.snapshot.cutoff
                else:
                    cut=self.decision_ms
                mode = 'live_closed' if self.clock_mode == 'live_advancing' else 'strict_asof'
                prof = None
                profile_reason_override = None
                if h and (not loaded or (loaded.get('provenance') or {}).get('tool') != 'live_price_and_bars'):
                    cards = [r for r in (loaded or {}).get('rows', []) if r.get('symbol') == sym]
                    meta = self.reader.inspect(h) if self.reader else {}
                    available = meta.get('available_ms')
                    if available is None and self.reader is not None:
                        reg_entry = (getattr(self.reader, 'registry', None) or {}).get(h)
                        if isinstance(reg_entry, dict):
                            available = reg_entry.get('available_ms')
                    is_late = (
                        (type(available) is int and available > self.decision_ms)
                        or (load_err is not None and 'future' in load_err)
                        or ('future' in str(meta.get('limitation') or ''))
                    )
                    if is_late:
                        prof = {}
                        profile_reason_override = (
                            'evidence became available after live decision'
                            if mode == 'live_closed'
                            else 'evidence became available after historical decision'
                        )
                    elif len(cards) == 1 and type(available) is int and available <= self.decision_ms:
                        prof = cards[0]
                    else:
                        prof = {}
                res = am.developing_structure(
                    bars, profile=prof, cutoff_ms=cut, recent_bars=a.get('recent_bars'),
                    mode=mode, decision_ms=self.decision_ms)
                if profile_reason_override and isinstance(res.get('profile_position'), dict):
                    res['profile_position']['reason'] = profile_reason_override
                return _lineage_finish(res)
            if op=='flow_oi_co_movement':
                flow_handles=a.get('handles') or ([h] if h else [])
                if not a.get('oi_handle') or not sym or not 1 <= len(flow_handles) <= 16:
                    raise ValueError('flow_oi_co_movement requires a symbol, flow handles and oi_handle')
                if len(set(flow_handles)) != len(flow_handles):
                    raise ValueError('flow handles must be distinct')
                frows=[r for ref in flow_handles for r in _load(ref).get('rows', []) if r.get('symbol')==sym]
                orows=list(am.positioning_rows(_load(a['oi_handle']),sym))
                return _lineage_finish(am.flow_oi_co_movement(
                    frows, orows, bucket_ms=a.get('bucket_ms'),
                    observation_cutoff_ms=self.decision_ms, decision_ms=self.decision_ms))
            raise ValueError(f'unsupported live_v4_primitives op: {op!r}')
        if method=='validate_draft':
            d=a['draft']
            if type(a.get('full_receipt',False)) is not bool:raise ValueError('full_receipt must be boolean')
            if d.get('decision_ms')!=self.decision_ms:
                raise ValueError(f'draft decision clock differs from bound clock ({self.decision_ms}); refresh context and revalidate evidence at that clock')
            receipt=validate_draft(d,self.context,reader=self.reader,authorized_handles=self.authorized_handles,chart_verifier=lambda vr,hs:verify_record(vr,hs,chart_dir=self.chart_dir,snapshot=self.snapshot,reader=self.reader),require_two_book=self.require_two_book,prior_revisions_by_id=self.prior_revisions_by_id)
            return receipt if a.get('full_receipt') else compact_receipt(receipt)
        raise ValueError('unsupported C04 method')

"""Host-bound portable tool facade. Not an OpenBot registration or MCP server.
The developer binds owner-authorized paths/registry/clock at construction, then
exposes only allowlisted methods. Agent cannot choose filesystem roots or clocks.
"""
import copy
import re
import uuid
from pathlib import Path
from c04_context import prepare,candidate,report,sha256,_case_path,permitted_evidence_scope
from c04_economics import geometry,carry_sensitivity,settlements_for_horizon,reference_friction,adjusted_geometry,bps_to_pct,pct_to_bps
from c04_diagnostics import count_claim,watermark_relation
from c04_handover import validate_draft, compact_receipt
from c04_projection import project
from c04_tool_schema import normalize,SCHEMAS
from c04_visual_receipts import store_chart_receipt,verify_record
from c03_dossier import assess_handoff_freshness
from visual_worker import build_neutral_c1_packet,record_c2_adjudication


class C04Workspace:
    def __init__(self,case_root,*,run_id,cutoff_ms,handover_sha256,decision_ms,reader=None,snapshot=None,chart_dir=None,authorized_handles=(),direct_image_transport_verified=False,require_two_book=False,release_version=None):
        if type(require_two_book) is not bool:raise ValueError('require_two_book must be boolean (owner-bound)')
        self.require_two_book=require_two_book;self.release_version=release_version
        if type(decision_ms) is not int or decision_ms<cutoff_ms:raise ValueError('invalid bound decision clock')
        if reader is not None and reader.decision_ms!=decision_ms:raise ValueError('reader clock mismatch')
        if snapshot is not None and (snapshot.run_id!=run_id or snapshot.cutoff!=cutoff_ms):raise ValueError('snapshot identity mismatch')
        self.case_root=Path(case_root).resolve();self.reader=reader;self.snapshot=snapshot
        self.chart_dir=Path(chart_dir).resolve() if chart_dir is not None else None
        if self.chart_dir is not None and (self.chart_dir==self.case_root or self.case_root in self.chart_dir.parents):raise ValueError('chart output must be outside inherited case')
        self.decision_ms=decision_ms
        self.direct_image_transport_verified=bool(direct_image_transport_verified)
        self.context=prepare(self.case_root,reader=reader,expected_run_id=run_id,expected_cutoff_ms=cutoff_ms,expected_handover_sha256=handover_sha256)
        self.authorized_handles=tuple(dict.fromkeys(authorized_handles or ()))
        self.permitted_handles=permitted_evidence_scope(self.context,reader=self.reader,authorized_handles=self.authorized_handles)
    def capabilities(self):
        return {'mode':'offline_draft_only','decision_ms':self.decision_ms,'source_run_id':self.context['source_run_id'],'require_two_book':self.require_two_book,'release_version':self.release_version,
                'methods':['capabilities','context','candidate','report','evidence_status','artifact','artifact_unqualified','geometry','carry','settlements','friction','adjusted','bps_to_pct','pct_to_bps','count_claim','watermark','frozen_measures','frozen_measures_batch','frozen_microstructure','frozen_bars','frozen_chart','handoff_freshness','build_c1_packet','record_c2_adjudication','validate_draft'],
                'exact_artifacts_available':self.reader is not None,'permitted_handle_count':len(self.permitted_handles),
                'frozen_bars_available':self.snapshot is not None,'local_render_available':self.snapshot is not None and self.chart_dir is not None,
                'direct_image_transport_verified':self.direct_image_transport_verified,'specialist_network_enabled':False,'state_publication_enabled':False,'production_routable':False}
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
        if method=='context':require();return copy.deepcopy(self.context)
        if method=='candidate':
            require('opportunity_id')
            if sha256(_case_path(self.case_root,'c03_handover.json'))!=self.context['handover_sha256']:raise ValueError('bound handover changed')
            return candidate(self.case_root,a['opportunity_id'])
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
        funcs={'geometry':geometry,'carry':carry_sensitivity,'settlements':settlements_for_horizon,'friction':reference_friction,'adjusted':adjusted_geometry,'bps_to_pct':bps_to_pct,'pct_to_bps':pct_to_bps,'count_claim':count_claim,'watermark':watermark_relation,'record_c2_adjudication':record_c2_adjudication}
        if method in funcs:return funcs[method](**a)
        if method=='build_c1_packet':
            chart_records=a.get('chart_records')
            if not isinstance(chart_records,list) or not chart_records:raise ValueError('chart_records required')
            if self.chart_dir is None:raise ValueError('bound chart directory unavailable')
            if self.chart_dir is not None:
                for rec in chart_records:
                    rp=Path(str(rec.get('path',''))).resolve()
                    if self.chart_dir not in rp.parents and rp.parent!=self.chart_dir:raise ValueError('chart path outside bound chart_dir')
            return build_neutral_c1_packet(**a)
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
        if method in ('frozen_measures','frozen_microstructure','frozen_bars','frozen_chart'):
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
            if not {'symbol','lane','bars'}<=set(a) or not set(a)<={'symbol','lane','bars','include_oi','include_approx_overlays'}:
                raise ValueError("expected arguments ('symbol', 'lane', 'bars') and optional 'include_oi'/'include_approx_overlays'")
            if self.chart_dir is None:raise ValueError('chart destination unavailable')
            output=self.chart_dir/(uuid.uuid4().hex+'.png')
            if type(a.get('include_oi',True)) is not bool:raise ValueError('include_oi must be boolean')
            if type(a.get('include_approx_overlays',True)) is not bool:raise ValueError('include_approx_overlays must be boolean')
            result=self.snapshot.chart(a['symbol'],a['lane'],output,a['bars'],include_oi=a.get('include_oi',True),include_approx_overlays=a.get('include_approx_overlays',True))
            store_chart_receipt(self.chart_dir,result)
            return result
        if method=='validate_draft':
            d=a['draft']
            if type(a.get('full_receipt',False)) is not bool:raise ValueError('full_receipt must be boolean')
            if d.get('decision_ms')!=self.decision_ms:raise ValueError('draft decision clock differs from bound clock')
            receipt=validate_draft(d,self.context,reader=self.reader,authorized_handles=self.authorized_handles,chart_verifier=lambda vr,hs:verify_record(vr,hs,chart_dir=self.chart_dir,snapshot=self.snapshot,reader=self.reader),require_two_book=self.require_two_book)
            return receipt if a.get('full_receipt') else compact_receipt(receipt)
        raise ValueError('unsupported C04 method')

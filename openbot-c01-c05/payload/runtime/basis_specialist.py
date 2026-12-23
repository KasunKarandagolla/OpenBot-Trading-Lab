"""Authenticated, read-only Basis specialist layer. Credentials are owner-provisioned;
no key rotation, anonymous fallback, browser mutations, or native budget coupling.
Provider limits and local coverage checks are intentionally separate.
"""
import concurrent.futures as cf
import hashlib
import json
import math
import os
import socket
import time
import uuid
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from decimal import Decimal, InvalidOperation
from c03_acquisition import _file_lock
from c03_evidence import write_json, digest
from basis_mcp_min import ENDPOINT, PROTOCOL, MAX_BYTES, _NoRedirect

TOOLS={'orderflow_read','orderbook_read','market_dominance','hyperliquid_whale_read','screener_run','market_candles','formula_evaluate','market_relationships','market_derivatives','indicator_compute','daytrade_opportunity_scan','catalog_search','catalog_describe'}
KEYS={'BASIS_API_KEY','BASIS_API_KEY2'}
STOP_HTTP={401,403,418,429,451}
LIVE_NOTE='Later/provider-timed observation; not assumed aligned to original closed-bar cutoff.'

def utc_day(): return datetime.now(timezone.utc).date().isoformat()
def canonical(obj): return json.dumps(obj,sort_keys=True,allow_nan=False,separators=(',',':'))
def keyhash(obj): return hashlib.sha256(canonical(obj).encode()).hexdigest()
def read(p,default=None): return json.loads(p.read_text(encoding='utf-8')) if p.exists() else default

EVIDENCE_NEED_CLASSES = frozenset(('native_sufficient', 'specialist_enhanced', 'specialist_required'))
NO_ROTATION_HTTP = frozenset((403, 418, 429, 451))


def policy(s):
    p=s.get('basis_policy',{})
    if not isinstance(p,dict):raise ValueError('basis policy must be object')
    defaults={
        'key_alias':'BASIS_API_KEY',
        'secondary_key_alias':None,
        'allow_auth_failover':False,
        'vault_files':{},
        'daily_http_limit':10000,
        'c05_reserve_http':0,
        'caller_role':'research',
        'prior_usage_today':0,
        'prior_usage_utc_day':None,
        'workers':2,
        'profile_workers':1,
        'operation_timeout_s':120,
        'endpoint_breaker_threshold':3,
        'endpoint_cooldown_s':60,
    }
    p={**defaults,**p}
    if p['key_alias'] not in KEYS or not isinstance(p['vault_files'],dict) or set(p['vault_files'])-KEYS:raise ValueError('invalid Basis credential selector')
    if p['secondary_key_alias'] is not None:
        if p['secondary_key_alias'] not in KEYS or p['secondary_key_alias']==p['key_alias']:
            raise ValueError('invalid secondary_key_alias')
    if type(p['allow_auth_failover']) is not bool:
        raise ValueError('allow_auth_failover must be bool')
    if p['caller_role'] not in ('research','c05'):
        raise ValueError('invalid caller_role')
    if any(not isinstance(v,str) or not Path(v).is_absolute() or Path(v).name!=k for k,v in p['vault_files'].items()):raise ValueError('Basis vault references must be absolute files named by alias')
    for k,lo,hi in [('daily_http_limit',1,10000),('c05_reserve_http',0,10000),('prior_usage_today',0,10000),('workers',1,6),('profile_workers',1,6),('operation_timeout_s',1,3600),('endpoint_breaker_threshold',1,20),('endpoint_cooldown_s',1,3600)]:
        if type(p[k]) is not int or not lo<=p[k]<=hi:raise ValueError('invalid Basis policy: '+k)
    if p['c05_reserve_http']>p['daily_http_limit']:raise ValueError('c05_reserve_http exceeds daily_http_limit')
    if p['prior_usage_today'] and not p['prior_usage_utc_day']:raise ValueError('prior usage needs explicit UTC day')
    return p

class BasisRoute:
    def _load_alias_secret(self, alias):
        try:
            path = self.p['vault_files'].get(alias)
            sec = (Path(path).read_text(encoding='utf-8-sig') if path else os.environ.get(alias, '')).strip()
        except OSError:
            return None
        if not sec or any(c in sec for c in '\r\n'):
            return None
        return sec

    def __init__(self,private_root,run_id,settings,opener=None,ledger=None,clock=time.time):
        self.root=Path(private_root);self.root.mkdir(parents=True,exist_ok=True)
        self.run_id=str(run_id)
        self.reservation_owner=uuid.uuid4().hex
        self.last_response_retrieved_ms=None
        self.last_response_reused=False
        self.clock=clock
        self.run=self.root/'sessions'/self.run_id;self.run.mkdir(parents=True,exist_ok=True)
        self.p=policy({'basis_policy':settings});self.alias=self.p['key_alias']
        self.failover_used=False
        self.failover_reason=None
        self._auth_failover_attempted=False
        selected=read(self.run/'auth_selection.json',{})
        if (selected.get('day')==utc_day() and self.p['allow_auth_failover']
                and selected.get('alias')==self.p['secondary_key_alias'] and selected.get('alias')):
            self.alias=selected['alias'];self._auth_failover_attempted=True
        sec=self._load_alias_secret(self.alias)
        if not sec and self.p['allow_auth_failover'] and self.p['secondary_key_alias']:
            sec2=self._load_alias_secret(self.p['secondary_key_alias'])
            if sec2:
                self.alias=self.p['secondary_key_alias']
                sec=sec2
                self.failover_used=True
                self.failover_reason='primary_missing_or_unusable'
                self._auth_failover_attempted=True
        if not sec:
            raise RuntimeError('BASIS_CREDENTIAL_UNAVAILABLE')
        self.secret=sec
        self.fingerprint=hashlib.sha256(self.secret.encode()).hexdigest()
        self.opener=opener or urllib.request.build_opener(_NoRedirect())
        self.ledger=ledger
        self.daily=self.root/'daily.json';self.state=self.run/'session.json';self.lock=self.run/'session.lock'
        self.transport_state=self.run/'transport_state.json';self.transport_lock=self.run/'transport.lock'
        self.endpoint_breakers_path=self.root/'endpoint_breakers.json';self.endpoint_breakers_lock=self.root/'endpoint_breakers.lock'
        self.run_ledger_path=self.run/'basis_http_ledger.json';self.run_ledger_lock=self.run/'basis_http_ledger.lock'

    def _try_auth_failover(self):
        """Bounded one-shot failover ONLY on confirmed HTTP 401 when authorized."""
        if self._auth_failover_attempted or not self.p['allow_auth_failover'] or not self.p['secondary_key_alias']:
            return False
        with _file_lock(self.lock,timeout_s=60):
            self._auth_failover_attempted=True
            sec2=self._load_alias_secret(self.p['secondary_key_alias'])
            if not sec2:return False
            self.alias=self.p['secondary_key_alias']
            self.secret=sec2
            self.fingerprint=hashlib.sha256(self.secret.encode()).hexdigest()
            self.failover_used=True
            self.failover_reason='confirmed_http_401'
            state=read(self.state,{})
            if state.get('fingerprint')!=self.fingerprint:
                self.state.unlink(missing_ok=True)
            write_json(self.run/'auth_selection.json',{'alias':self.alias,'day':utc_day()})
            # Do not clear quota/transport/provider stops.
            if read(self.run/'stopped.json',{}).get('reason')=='HTTP_401':
                (self.run/'stopped.json').unlink(missing_ok=True)
        return True

    def _endpoint_breaker_check(self, tool_name):
        if not tool_name:
            return
        with _file_lock(self.endpoint_breakers_lock, timeout_s=30):
            st = read(self.endpoint_breakers_path, {}) or {}
            ent = st.get(tool_name)
            if isinstance(ent, dict) and self.clock() < float(ent.get('open_until', 0)):
                raise RuntimeError(f'BASIS_ENDPOINT_BREAKER_OPEN:{tool_name}')

    def _record_endpoint_outcome(self, tool_name, *, ok=False, error_label=None):
        if not tool_name:
            return
        with _file_lock(self.endpoint_breakers_lock, timeout_s=30):
            st = read(self.endpoint_breakers_path, {}) or {}
            if ok:
                if tool_name in st:
                    st[tool_name] = {'consecutive_failures': 0, 'open_until': 0, 'last_error': None}
                    write_json(self.endpoint_breakers_path, st)
                return
            ent = st.get(tool_name) or {'consecutive_failures': 0, 'open_until': 0, 'last_error': None}
            cfail = int(ent.get('consecutive_failures', 0)) + 1
            open_until = float(ent.get('open_until', 0))
            if cfail >= self.p['endpoint_breaker_threshold']:
                open_until = max(open_until, self.clock() + self.p['endpoint_cooldown_s'])
            st[tool_name] = {'consecutive_failures': cfail, 'open_until': open_until, 'last_error': error_label}
            write_json(self.endpoint_breakers_path, st)
    def _record_transport(self,ok=False,is_timeout=False,label=None):
        with _file_lock(self.transport_lock,timeout_s=60):
            if ok:
                if self.transport_state.exists():
                    write_json(self.transport_state,{'consecutive_failures':0,'consecutive_non_timeout':0,'last_error':None})
                return 0,0
            st=read(self.transport_state,{})
            cfail=int(st.get('consecutive_failures',0))+1
            nfail=int(st.get('consecutive_non_timeout',0))+(0 if is_timeout else 1)
            write_json(self.transport_state,{'consecutive_failures':cfail,'consecutive_non_timeout':nfail,'last_error':label})
            return cfail,nfail
    def _record_run_attempt(self,attempt_id,category,label,is_retry=False):
        cat=category if category in ('analytical','overhead') else 'unclassified'
        with _file_lock(self.run_ledger_lock,timeout_s=60):
            rec=read(self.run_ledger_path,{})
            if not isinstance(rec,dict) or rec.get('schema')!='basis-run-http-ledger-v1':
                rec={'schema':'basis-run-http-ledger-v1','run_id':self.run_id,'alias':self.alias,'day':utc_day(),
                     'http_attempts':0,'analytical_attempts':0,'overhead_attempts':0,'unclassified_attempts':0,
                     'retries':0,'failures':0,'cancelled_after_dispatch':0,'by_label':{},'attempts':{}}
            if attempt_id not in rec['attempts']:
                rec['attempts'][attempt_id]={'category':cat,'label':label,'is_retry':bool(is_retry),'status':'dispatched','ts_ms':int(time.time()*1000)}
                rec['http_attempts']+=1
                rec[cat+'_attempts']+=1
                if is_retry:rec['retries']+=1
                rec['by_label'][label]=rec['by_label'].get(label,0)+1
                write_json(self.run_ledger_path,rec)
        if self.ledger is not None:
            self.ledger.record_basis_http(attempt_id,cat,label,alias=self.alias,is_retry=is_retry,status='dispatched')

    def _finish_run_attempt(self,attempt_id,outcome,error_label=None):
        with _file_lock(self.run_ledger_lock,timeout_s=60):
            rec=read(self.run_ledger_path,{})
            if isinstance(rec,dict) and isinstance(rec.get('attempts'),dict) and attempt_id in rec['attempts']:
                entry=rec['attempts'][attempt_id]
                prev=entry.get('status')
                entry['status']=outcome
                if error_label:entry['error_label']=str(error_label)[:120]
                if prev=='dispatched':
                    if outcome=='cancelled_after_dispatch':
                        rec['cancelled_after_dispatch']=rec.get('cancelled_after_dispatch',0)+1
                        rec['failures']+=1
                    elif outcome!='ok':
                        rec['failures']+=1
                write_json(self.run_ledger_path,rec)
        if self.ledger is not None:
            self.ledger.finish_basis_http(attempt_id,outcome,error_label=error_label)

    def run_accounting_summary(self):
        with _file_lock(self.run_ledger_lock,timeout_s=60):
            rec=read(self.run_ledger_path,{})
        if not isinstance(rec,dict) or rec.get('schema')!='basis-run-http-ledger-v1':
            return {'run_id':self.run_id,'alias':self.alias,'http_attempts':0,'analytical_attempts':0,'overhead_attempts':0,'unclassified_attempts':0,'retries':0,'failures':0,'cancelled_after_dispatch':0,'by_label':{}}
        return {k:rec.get(k) for k in ('run_id','alias','day','http_attempts','analytical_attempts','overhead_attempts','unclassified_attempts','retries','failures','cancelled_after_dispatch','by_label')}

    def _read_daily_strict(self):
        if not self.daily.exists():
            return {}
        try:
            data = json.loads(self.daily.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError('daily ledger not dict')
            return data
        except (OSError, ValueError, TypeError):
            raise RuntimeError('BASIS_LEDGER_CORRUPT') from None

    def reserve(self,method,*,label=None,is_retry=False,is_pagination=False,op_key=None):
        cat=method if method in ('analytical','overhead') else 'unclassified'
        attempt_id=uuid.uuid4().hex
        now_s=self.clock()
        with _file_lock(self.root/'daily.lock'):
            day=utc_day();d=self._read_daily_strict()
            if d.get('day')!=day:
                d={'day':day,'http_attempts':0,'analytical_attempts':0,'overhead_attempts':0,'unclassified_attempts':0,
                   'pagination_attempts':0,'retry_attempts':0,'cache_hits':0,'seed':0,'cooldown_until':0,'by_run':{},'in_flight':{}}
            if self.p['prior_usage_utc_day']==day:d['seed']=max(d['seed'],self.p['prior_usage_today'])
            # Provider throttling ALWAYS wins over C05 priority
            if now_s<d.get('cooldown_until',0):raise RuntimeError('BASIS_PROVIDER_COOLDOWN')
            used=d['seed']+d['http_attempts']
            cap=min(d.get('owner_daily_cap',self.p['daily_http_limit']),self.p['daily_http_limit'])
            d['owner_daily_cap']=cap
            if used>=cap:raise RuntimeError('BASIS_DAILY_LOCAL_ALLOWANCE_EXHAUSTED')
            reserve_c05=max(d.get('owner_c05_reserve',0),self.p['c05_reserve_http'])
            d['owner_c05_reserve']=reserve_c05
            if self.p['caller_role']!='c05' and reserve_c05>0:
                if used>=(cap-reserve_c05):
                    raise RuntimeError('BASIS_RESEARCH_ALLOWANCE_EXHAUSTED_C05_RESERVED')
            if op_key is not None and any(r.get('op_key')==op_key and r.get('state') in ('reserved_pre_dispatch','dispatched') for r in d.get('in_flight',{}).values()):
                raise RuntimeError('BASIS_OPERATION_IN_FLIGHT')
            d['http_attempts']+=1
            if cat=='analytical':d['analytical_attempts']+=1
            elif cat=='overhead':d['overhead_attempts']+=1
            else:d['unclassified_attempts']=d.get('unclassified_attempts',0)+1
            if is_pagination:d['pagination_attempts']=d.get('pagination_attempts',0)+1
            if is_retry:d['retry_attempts']=d.get('retry_attempts',0)+1
            d.setdefault('in_flight',{})[attempt_id]={
                'state':'reserved_pre_dispatch','owner':self.reservation_owner,'category':cat,'label':label or cat,
                'caller_role':self.p['caller_role'],'run_id':self.run_id,'op_key':op_key,'ts_ms':int(now_s*1000)
            }
            by_run=d.setdefault('by_run',{})
            rr=by_run.setdefault(self.run_id,{'alias':self.alias,'caller_role':self.p['caller_role'],'http_attempts':0,'analytical_attempts':0,'overhead_attempts':0,'unclassified_attempts':0,'retries':0,'cache_hits':0})
            rr['http_attempts']+=1
            rr[cat+'_attempts']=rr.get(cat+'_attempts',0)+1
            if is_retry:rr['retries']=rr.get('retries',0)+1
            write_json(self.daily,d)
        self._record_run_attempt(attempt_id,cat,label or cat,is_retry=is_retry)
        return attempt_id

    def mark_dispatched(self, attempt_id):
        with _file_lock(self.root/'daily.lock'):
            d=self._read_daily_strict()
            inf=d.get('in_flight')
            rec=inf.get(attempt_id) if isinstance(inf,dict) else None
            if d.get('day')!=utc_day() or not rec or rec.get('owner')!=self.reservation_owner or rec.get('state')!='reserved_pre_dispatch':
                raise RuntimeError('BASIS_RESERVATION_NOT_OWNED_OR_ACTIVE')
            rec['state']='dispatched'
            write_json(self.daily,d)

    def recover_pre_dispatch(self, attempt_id):
        """Recover a reservation ONLY if proven never dispatched; dispatched or uncertain attempts remain counted."""
        with _file_lock(self.root/'daily.lock'):
            d=self._read_daily_strict()
            inf=d.get('in_flight')
            if not isinstance(inf,dict) or attempt_id not in inf:
                return False
            rec=inf[attempt_id]
            if rec.get('owner')!=self.reservation_owner or rec.get('state')!='reserved_pre_dispatch':
                return False
            cat=rec.get('category','unclassified')
            d['http_attempts']=max(0,d.get('http_attempts',0)-1)
            k=cat+'_attempts'
            d[k]=max(0,d.get(k,0)-1)
            rr=(d.get('by_run') or {}).get(rec.get('run_id'))
            if isinstance(rr,dict):
                rr['http_attempts']=max(0,rr.get('http_attempts',0)-1)
                rr[k]=max(0,rr.get(k,0)-1)
            del inf[attempt_id]
            write_json(self.daily,d)
            return True

    def finalize_attempt(self, attempt_id):
        with _file_lock(self.root/'daily.lock'):
            d=self._read_daily_strict()
            inf=d.get('in_flight')
            if isinstance(inf,dict) and attempt_id in inf and inf[attempt_id].get('owner')==self.reservation_owner:
                del inf[attempt_id]
                write_json(self.daily,d)

    def record_cache_hit(self, label='cache_hit'):
        """Record a cache hit with ZERO HTTP charge."""
        with _file_lock(self.root/'daily.lock'):
            day=utc_day();d=self._read_daily_strict()
            if d.get('day')!=day:
                d={'day':day,'http_attempts':0,'analytical_attempts':0,'overhead_attempts':0,'unclassified_attempts':0,
                   'pagination_attempts':0,'retry_attempts':0,'cache_hits':0,'seed':0,'cooldown_until':0,'by_run':{},'in_flight':{}}
            d['cache_hits']=d.get('cache_hits',0)+1
            rr=d.setdefault('by_run',{}).setdefault(self.run_id,{'alias':self.alias,'caller_role':self.p['caller_role'],'http_attempts':0,'analytical_attempts':0,'overhead_attempts':0,'unclassified_attempts':0,'retries':0,'cache_hits':0})
            rr['cache_hits']=rr.get('cache_hits',0)+1
            write_json(self.daily,d)
        if self.ledger is not None:
            self.ledger.record_basis_cache_hit(label=label)

    def stop(self,reason,cooldown=0):
        # Separate stop file avoids deadlock with session initialization lock.
        write_json(self.run/'stopped.json',{'reason':reason})
        if cooldown:
            with _file_lock(self.root/'daily.lock'):
                d=read(self.daily,{})
                if d.get('day')==utc_day():
                    d['cooldown_until']=max(d.get('cooldown_until',0),self.clock()+cooldown);write_json(self.daily,d)

    def rpc(self,method,params,sid=None,notification=False,analytical=False,heavy=False,is_retry=False,op_key=None):
        if (self.run/'stopped.json').exists():raise RuntimeError('BASIS_ROUTE_STOPPED')
        cat='analytical' if analytical else 'overhead'
        lbl=params.get('name',method) if method=='tools/call' and isinstance(params,dict) else method
        attempt_id=self.reserve(cat,label=lbl,is_retry=is_retry,op_key=op_key)
        ident=uuid.uuid4().hex;payload={'jsonrpc':'2.0','method':method,'params':params}
        if not notification:payload['id']=ident
        h={'Accept':'application/json, text/event-stream','Content-Type':'application/json','Authorization':'Bearer '+self.secret}
        if method!='initialize':h['MCP-Protocol-Version']=PROTOCOL
        if sid:h['Mcp-Session-Id']=sid
        req=urllib.request.Request(ENDPOINT,data=canonical(payload).encode(),headers=h,method='POST')
        self.mark_dispatched(attempt_id)
        stage='connect_open'
        tool_scope=lbl if analytical else None
        try:
            with self.opener.open(req,timeout=35) as r:
                stage='read_body'
                raw=r.read(MAX_BYTES+1);new_sid=r.headers.get('Mcp-Session-Id')
        except urllib.error.HTTPError as e:
            self._finish_run_attempt(attempt_id,'http_error',f'HTTP_{e.code}')
            self.finalize_attempt(attempt_id)
            if e.code==401:
                # Caller must leave the session mutex and re-handshake; never replay a bare session-bound RPC.
                pass
            elif e.code in NO_ROTATION_HTTP:
                # ZERO key rotation on 429/403/418/451; enforce cross-process cooldown
                retry=e.headers.get('Retry-After','') if e.headers else ''
                try:delay=max(60,int(retry))
                except ValueError:
                    try:
                        from email.utils import parsedate_to_datetime
                        delay=max(60,parsedate_to_datetime(retry).timestamp()-self.clock())
                    except (ValueError,TypeError,OverflowError):delay=60
                self.stop('HTTP_'+str(e.code),delay if e.code in (429,403,418,451) else 0)
            elif e.code>=500:
                if tool_scope:
                    # Endpoint-scoped failure does not poison unrelated healthy tools
                    self._record_endpoint_outcome(tool_scope,ok=False,error_label=f'HTTP_{e.code}:{stage}')
                if tool_scope in (None,'market_dominance'):
                    # The designated lightweight health probe retains route-level failure semantics.
                    # Targeted specialist failures are isolated to their own endpoint.
                    cfail,nfail=self._record_transport(ok=False,is_timeout=False,label=f'HTTP_{e.code}:{stage}')
                    if nfail>=2 or cfail>=3:self.stop('HTTP_'+str(e.code),60)
            raise RuntimeError('HTTP_'+str(e.code)) from None
        except (OSError,TimeoutError) as exc:
            reason=getattr(exc,'reason',exc)
            reason_cls=type(reason).__name__
            is_timeout=isinstance(exc,(TimeoutError,socket.timeout)) or isinstance(reason,(TimeoutError,socket.timeout)) or 'timed out' in str(reason).lower()
            label=f'{stage}:{reason_cls}'
            self._finish_run_attempt(attempt_id,'timeout' if is_timeout else 'transport_error',label)
            self.finalize_attempt(attempt_id)
            if tool_scope:
                self._record_endpoint_outcome(tool_scope,ok=False,error_label=label)
            if tool_scope in (None,'market_dominance'):
                cfail,nfail=self._record_transport(ok=False,is_timeout=is_timeout,label=label)
                if nfail>=2 or (not heavy and cfail>=3) or cfail>=5:
                    self.stop('PERSISTENT_TRANSPORT_UNAVAILABILITY:'+label)
            raise RuntimeError(('BASIS_OPERATION_TIMEOUT:' if is_timeout else 'BASIS_TRANSPORT_FAILURE:')+label) from None
        except BaseException as exc:
            self._finish_run_attempt(attempt_id,'cancelled_after_dispatch',type(exc).__name__)
            self.finalize_attempt(attempt_id)
            raise
        self._record_transport(ok=True)
        if tool_scope:
            self._record_endpoint_outcome(tool_scope,ok=True)
        self.finalize_attempt(attempt_id)
        if len(raw)>MAX_BYTES:
            self._finish_run_attempt(attempt_id,'response_size_limit','BASIS_RESPONSE_SIZE_LIMIT')
            raise RuntimeError('BASIS_RESPONSE_SIZE_LIMIT')
        if notification:
            self._finish_run_attempt(attempt_id,'ok')
            return {},new_sid
        try:
            text=raw.decode('utf-8');env=None
            if text.lstrip().startswith(('event:','data:',':')):
                for block in text.replace('\r\n','\n').split('\n\n'):
                    data='\n'.join(x[5:].lstrip() for x in block.splitlines() if x.startswith('data:'))
                    if data:
                        m=json.loads(data)
                        if m.get('id')==ident:env=m;break
            else:env=json.loads(text)
            if not isinstance(env,dict) or env.get('id')!=ident or 'error' in env or not isinstance(env.get('result'),dict):raise ValueError()
            result=env['result']
            # Never emit raw session identifiers or credentials, including echoed provider fields.
            def scrub(v):
                if isinstance(v,str):
                    for secret in (self.secret,sid,new_sid):
                        if secret:v=v.replace(secret,'[REDACTED]')
                    return v
                if isinstance(v,list):return [scrub(x) for x in v]
                if isinstance(v,dict):return {scrub(k):scrub(x) for k,x in v.items()}
                return v
            self._finish_run_attempt(attempt_id,'ok')
            return scrub(result),new_sid
        except (ValueError,TypeError,UnicodeError,AttributeError):
            self._finish_run_attempt(attempt_id,'invalid_rpc','BASIS_INVALID_RPC')
            raise RuntimeError('BASIS_INVALID_RPC') from None
    def connect(self):
        try:return self._connect_once()
        except RuntimeError as exc:
            if str(exc)!='HTTP_401':raise
            if not self._try_auth_failover():
                self.stop('HTTP_401');raise
            try:return self._connect_once()
            except RuntimeError as retry:
                if str(retry)=='HTTP_401':self.stop('HTTP_401')
                raise

    def _connect_once(self):
        with _file_lock(self.lock,timeout_s=180):
            if (self.run/'stopped.json').exists():raise RuntimeError('BASIS_ROUTE_STOPPED')
            state=read(self.state,{})
            if state.get('fingerprint')==self.fingerprint and state.get('alias')==self.alias and state.get('day')==utc_day():return state
            init,sid=self.rpc('initialize',{'protocolVersion':PROTOCOL,'capabilities':{},'clientInfo':{'name':'openbot-specialist','version':'1.1.7'}})
            if init.get('protocolVersion')!=PROTOCOL or not sid:raise RuntimeError('BASIS_PROTOCOL_MISMATCH')
            self.rpc('notifications/initialized',{},sid,notification=True)
            # Qualified no-code account resolution probe. Accept only the known authenticated
            # inactive-browser response. Do not attach/read browser content or expose this tool to model.
            auth,_=self.rpc('tools/call',{'name':'live_connect','arguments':{}},sid)
            texts=[x.get('text','') for x in auth.get('content',[]) if isinstance(x,dict)]
            joined=' '.join(texts)
            if auth.get('isError') and any(t.startswith('Live MCP is not on in Basis.') for t in texts):
                auth_status='verified_authenticated'
            elif 'anonymous' in joined.lower() or 'sign in' in joined.lower() or 'pass the code' in joined.lower():
                state={'sid':None,'fingerprint':self.fingerprint,'alias':self.alias,'day':utc_day(),'auth_status':'verified_anonymous','tools':{}}
                write_json(self.state,state)
                self.stop('AUTHENTICATION_NOT_ESTABLISHED');raise RuntimeError('BASIS_AUTHENTICATION_NOT_ESTABLISHED')
            else:
                state={'sid':None,'fingerprint':self.fingerprint,'alias':self.alias,'day':utc_day(),'auth_status':'unknown_auth','tools':{}}
                write_json(self.state,state)
                self.stop('AUTHENTICATION_NOT_ESTABLISHED');raise RuntimeError('BASIS_AUTHENTICATION_NOT_ESTABLISHED')
            tools={};cursor=None
            while True:
                listed,_=self.rpc('tools/list',{'cursor':cursor} if cursor else {},sid)
                for t in listed.get('tools',[]):
                    if t.get('name') in TOOLS and t.get('annotations',{}).get('readOnlyHint') is True:tools[t['name']]=t['inputSchema']
                nxt=listed.get('nextCursor')
                if not nxt:break
                if nxt==cursor:raise RuntimeError('BASIS_CATALOGUE_CURSOR_LOOP')
                cursor=nxt
            state={'sid':sid,'fingerprint':self.fingerprint,'alias':self.alias,'day':utc_day(),'auth_status':auth_status,'tools':tools}
            write_json(self.state,state);return state
    def auth_summary(self):
        state=read(self.state,{})
        stopped=read(self.run/'stopped.json',{})
        return {'alias':self.alias,'auth_status':state.get('auth_status','unknown_auth'),'day':state.get('day'),'stopped_reason':stopped.get('reason')}
    def _validate_call(self,name,args,state):
        if name not in TOOLS:raise ValueError('unapproved Basis tool')
        schema=state['tools'].get(name)
        if not schema:raise RuntimeError('BASIS_TOOL_NOT_QUALIFIED_BY_CURRENT_CATALOGUE')
        if not isinstance(args,dict) or set(args)-set(schema.get('properties',{})) or not set(schema.get('required',[]))<=set(args):raise ValueError('Basis arguments do not match current catalogue')
        # All market tools must be explicit, never rely on mutable chart state/ref.
        if name in {'market_candles','formula_evaluate','indicator_compute','market_derivatives','orderflow_read','orderbook_read'}:
            if not all(args.get(k) for k in ('symbol','exchange','market')) or 'ref' in args:raise ValueError('explicit exchange, market and symbol required; no workspace reference')
        if name in {'market_candles','formula_evaluate','indicator_compute','market_relationships','screener_run','daytrade_opportunity_scan'} and not args.get('timeframe'):raise ValueError('explicit timeframe required')
        if name in {'market_relationships','screener_run','daytrade_opportunity_scan'} and not all(args.get(k) for k in ('exchange','market')):raise ValueError('explicit exchange and market required')
        if args.get('includeForming'):raise ValueError('forming bars not allowed in specialist calculations')
        return schema

    def call(self,name,args,*,reuse_exact=False):
        # Fresh transport is the public default: identical arguments do NOT imply identical
        # observation time or provider health. Exact coalescing requires explicit opt-in.
        # Failed/uncertain dispatch is never cached and its allowance is not refunded.
        self.last_response_retrieved_ms=None;self.last_response_reused=False
        if name not in TOOLS:raise ValueError('unapproved Basis tool')
        if not isinstance(args,dict) or type(reuse_exact) is not bool:raise ValueError('invalid arguments or reuse_exact flag')
        state=self.connect()
        schema=self._validate_call(name,args,state)
        key=keyhash({'v':2,'credential_scope':self.fingerprint,'tool':name,'schema':schema,'args':args})
        cache=self.root/'operation_cache';cache.mkdir(exist_ok=True)
        with _file_lock(cache/(key+'.lock'),timeout_s=180):
            # Recheck authority after waiting on another operation, before returning any cache.
            state=self.connect()
            current_schema=self._validate_call(name,args,state)
            self._endpoint_breaker_check(name)
            if current_schema!=schema or key!=keyhash({'v':2,'credential_scope':self.fingerprint,'tool':name,'schema':current_schema,'args':args}):
                raise RuntimeError('BASIS_OPERATION_SCOPE_CHANGED_RETRY')
            path=cache/(key+'.json')
            if reuse_exact:
                with _file_lock(self.root/'daily.lock'):
                    d=self._read_daily_strict()
                    cooldown=d.get('day')==utc_day() and self.clock()<d.get('cooldown_until',0)
                with _file_lock(self.endpoint_breakers_lock,timeout_s=30):
                    health=read(self.endpoint_breakers_path,{}).get(name,{})
                try:r=read(path,{})
                except (ValueError,OSError):r={}
                if not isinstance(r,dict):r={}
                stamp=r.get('retrieved_ms');value=r.get('value')
                if (not cooldown and not health.get('consecutive_failures',0) and
                    type(stamp) is int and 0<=int(self.clock()*1000)-stamp<=2000 and
                    isinstance(value,dict) and value.get('isError') is False and value.get('items') and
                    r.get('sha256')==keyhash(value) and not (self.run/'stopped.json').exists()):
                    self.record_cache_hit(name)
                    self.last_response_retrieved_ms=stamp;self.last_response_reused=True
                    return value
            # Invalidate old success BEFORE dispatch. A failed fresh call cannot expose it later.
            path.unlink(missing_ok=True)
            value=self._call_uncached(name,args,key)
            stamp=int(self.clock()*1000)
            self.last_response_retrieved_ms=stamp
            if reuse_exact and value.get('isError') is False and value.get('items') and state.get('fingerprint')==self.fingerprint:
                write_json(path,{'retrieved_ms':stamp,'value':value,'sha256':keyhash(value)})
            return value

    def _call_uncached(self,name,args,op_key):
        self._endpoint_breaker_check(name)
        state=self.connect();self._validate_call(name,args,state)
        heavy=(name=='orderflow_read')
        try:res,_=self.rpc('tools/call',{'name':name,'arguments':args},state['sid'],analytical=True,heavy=heavy,op_key=op_key)
        except RuntimeError as e:
            if str(e)=='HTTP_401':
                if not self._try_auth_failover():self.stop('HTTP_401');raise
            elif str(e)=='HTTP_404':
                with _file_lock(self.lock):
                    if read(self.state,{}).get('sid')==state['sid']:self.state.unlink(missing_ok=True)
            else:raise
            state=self.connect()
            schema=state['tools'].get(name)
            if not schema or set(args)-set(schema.get('properties',{})) or not set(schema.get('required',[]))<=set(args):
                raise RuntimeError('BASIS_RETRY_CATALOGUE_MISMATCH')
            try:res,_=self.rpc('tools/call',{'name':name,'arguments':args},state['sid'],analytical=True,heavy=heavy,is_retry=True,op_key=op_key)
            except RuntimeError as retry:
                if str(retry)=='HTTP_401':self.stop('HTTP_401')
                raise
        if res.get('isError'):
            msg=' '.join(str(b.get('text','')) for b in res.get('content',[]) if isinstance(b,dict)).lower()
            if 'try again in about a minute' in msg or 'rate limit' in msg or 'quota' in msg:
                delay=60
                if 'daily' in msg and ('quota' in msg or 'limit' in msg):delay=max(60,86400-int(time.time())%86400)
                self.stop('PROVIDER_COOLDOWN_OR_QUOTA',delay)
            # Retain provider-declared unavailability as evidence, without passing arbitrary prose as instructions.
            return {'isError':True,'items':[], 'provider_error':str(res.get('content',[]))[:1000]}
        items=[]
        if isinstance(res.get('structuredContent'),dict):items=[res['structuredContent']]
        else:
            for b in res.get('content',[]):
                if b.get('type')=='text':
                    try:items.append(json.loads(b['text']))
                    except (ValueError,KeyError):items.append(b.get('text',''))
        if not items:raise RuntimeError('BASIS_EMPTY_RESPONSE')
        return {'isError':False,'items':items}
    def catalogue(self):return self.connect()['tools']

# All footprint arithmetic below is trusted fixed data processing, not model code.
def dec(x):
    if isinstance(x,bool):raise ValueError('boolean numeric')
    v=Decimal(str(x))
    if not v.is_finite():raise ValueError('nonfinite numeric')
    return v

def ms(s):return int(datetime.fromisoformat(s.replace('Z','+00:00')).timestamp()*1000)
def window_check(value,symbol,market,start,end,bucket):
    """Return verified rows or explicit reason. `from` is first trade, not requested start."""
    try:
        if value.get('isError'):return None,value.get('reason','provider_error')
        v=value['items'][0]
        if v.get('evidenceType')!='executed_trades' or v.get('symbol')!=symbol or v.get('market')!=market or v.get('exchange')!='binance' or v.get('units',{}).get('volume')!='base asset':return None,'source_or_units_mismatch'
        if v.get('dataAvailable') is not True:return None,'data_unavailable'
        if v.get('coverageComplete') is not True or v.get('capped') is not False or v.get('aggregateRows',20000)>=20000:return None,'trade_cap_or_incomplete'
        if v.get('requestedMinutes')!=(end-start)//60000 or not start<=ms(v['from'])<=ms(v['to'])<=end:return None,'window_mismatch'
        if dec(v['bucketSize'])!=dec(bucket):return None,'bucket_mismatch'
        rows=v['footprint'];count=v['levelsTotal']
        if type(count) is not int or not 0<count<=40 or v.get('levelsShown')!=count or len(rows)!=count:return None,'price_levels_truncated'
        b=dec(bucket);seen=set();out=[]
        for r in rows:
            price,buy,sell=dec(r['price']),dec(r['buy']),dec(r['sell'])
            if price<=0 or buy<0 or sell<0 or price in seen or abs(price/b-(price/b).to_integral_value())>Decimal('0.0000001'):return None,'invalid_price_bins'
            seen.add(price);out.append((price,buy,sell))
        # Provider serializes rounded totals/rows; tolerate only documented output precision scale.
        for i,k in ((1,'buyVolume'),(2,'sellVolume')):
            if abs(sum((r[i] for r in out),Decimal(0))-dec(v[k]))>max(Decimal('0.00000001'),abs(dec(v[k]))*Decimal('0.000001')):return None,'row_total_mismatch'
        return out,'provider_complete'
    except (KeyError,TypeError,ValueError,InvalidOperation,IndexError,AttributeError):return None,'invalid_response'

def merge_profile(chunks,bucket,value_fraction=.70):
    """Explicit one-adjacent-row expansion; ties lower price. Empty price gaps are included."""
    b=dec(bucket);bins={}
    for rows in chunks:
        for p,buy,sell in rows:
            key=int((p/b).to_integral_value());x=bins.setdefault(key,[Decimal(0),Decimal(0)]);x[0]+=buy;x[1]+=sell
    if not bins:raise ValueError('empty profile')
    lo=min(bins);hi=max(bins)
    if hi-lo>100000:raise ValueError('profile price span too large for selected resolution')
    for k in range(lo,hi+1):bins.setdefault(k,[Decimal(0),Decimal(0)])
    total=sum(sum(v) for v in bins.values());buy=sum(v[0] for v in bins.values());sell=total-buy
    if total<=0:raise ValueError('zero volume profile')
    poc=max(sorted(bins),key=lambda k:sum(bins[k]));left=right=poc;inside=sum(bins[poc]);target=total*dec(value_fraction)
    while inside<target and (left>lo or right<hi):
        if right==hi or (left>lo and sum(bins[left-1])>=sum(bins[right+1])):left-=1;inside+=sum(bins[left])
        else:right+=1;inside+=sum(bins[right])
    rows=[dict(price=float(k*b),buy=float(v[0]),sell=float(v[1]),delta=float(v[0]-v[1]),volume=float(sum(v))) for k,v in sorted(bins.items())]
    return dict(poc=float(poc*b),val=float(left*b),vah=float(right*b),value_fraction=float(inside/total),target_fraction=value_fraction,bucket_size=float(b),buy=float(buy),sell=float(sell),total=float(total),delta=float(buy-sell),value_area_method='one adjacent bin expansion; tie lower; price bin labels, not precise boundaries',rows=rows)

def profile_windows(start,end,initial_minutes):
    while start<end:
        nxt=min(end,start+initial_minutes*60000);yield start,nxt;start=nxt

def window_coverage_hint(value):
    """Extract returned trade coverage bounds as a sizing aid only; never proof of completeness."""
    try:
        if not isinstance(value,dict) or value.get('isError'):return None
        v=(value.get('items') or [None])[0]
        if not isinstance(v,dict):return None
        cov=v.get('coveredSeconds')
        from_ms=ms(v['from']) if isinstance(v.get('from'),str) else None
        to_ms=ms(v['to']) if isinstance(v.get('to'),str) else None
        if cov is None and from_ms is not None and to_ms is not None and to_ms>=from_ms:cov=(to_ms-from_ms)/1000.0
        return {'from_ms':from_ms,'to_ms':to_ms,'covered_seconds':float(cov) if cov is not None and math.isfinite(float(cov)) else None,'capped':v.get('capped'),'aggregate_rows':v.get('aggregateRows')}
    except (ValueError,TypeError,KeyError,IndexError,AttributeError):return None

def _subdivide_window(a,z,why,hint,initial_minutes):
    total_min=(z-a)//60000
    mid_min=total_min//2
    cov=hint.get('covered_seconds') if hint else None
    from_ms=hint.get('from_ms') if hint else None
    to_ms=hint.get('to_ms') if hint else None
    # Forward-fill cap: provider starts near `a` and stops at 20k aggregateRows after `cov` seconds.
    if why=='trade_cap_or_incomplete' and cov is not None and 0<cov<total_min*60 and from_ms is not None and 0<=from_ms-a<=60000:
        safe_min=int((cov*0.85)//60)
        if int(cov//60)>=1 and safe_min*60>=cov:safe_min=max(1,int(cov//60)-1)
        left_min=max(1,min(mid_min,safe_min))
        split=a+left_min*60000
        right_min=(z-split)//60000
        if right_min>=max(left_min*2,2):
            chunk_min=max(left_min,min(initial_minutes,max(2,right_min//2)))
            return [(a,split)]+list(profile_windows(split,z,chunk_min))
        return [(a,split),(split,z)]
    # Backward-fill cap (defensive): provider ends near `z` and stops after `cov` seconds.
    if why=='trade_cap_or_incomplete' and cov is not None and 0<cov<total_min*60 and to_ms is not None and 0<=z-to_ms<=60000 and (from_ms is None or from_ms-a>60000):
        safe_min=int((cov*0.85)//60)
        if int(cov//60)>=1 and safe_min*60>=cov:safe_min=max(1,int(cov//60)-1)
        right_min=max(1,min(total_min-mid_min,safe_min))
        split=z-right_min*60000
        return [(a,split),(split,z)]
    mid=a+mid_min*60000
    return [(a,mid),(mid,z)]

def acquire_profile(fetch,start,end,bucket,symbol,market,initial_minutes=15,workers=1,timeout=120,details_out=None):
    """Bounded rounds; defaults sequential based on live contention evidence.
    Uses returned coverage bounds to avoid duplicate capped splits without ever assuming completeness.
    """
    todo=list(profile_windows(start,end,initial_minutes));complete=[];failed=[];handles=[];deadline=time.monotonic()+timeout;transport_failures=0
    stop_cause=None
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        while todo:
            if time.monotonic()>=deadline:
                stop_cause='operation_deadline_exceeded'
                break
            batch=todo[:workers];del todo[:workers]
            def one(w):
                a,z=w
                try:
                    val,h=fetch(a,z);rows,why=window_check(val,symbol,market,a,z,bucket);return w,rows,why,h,window_coverage_hint(val)
                except (RuntimeError,ValueError,OSError) as e:return w,None,str(e)[:160],None,None
            new_children=[];stop_loop=False
            for (a,z),rows,why,h,hint in pool.map(one,batch):
                if h:handles.append(h)
                if rows is not None:complete.append((a,z,rows))
                elif why in ('trade_cap_or_incomplete','price_levels_truncated') and z-a>60000:
                    new_children.extend(_subdivide_window(a,z,why,hint,initial_minutes))
                else:
                    failed.append({'start_ms':a,'end_ms':z,'attempted':True,'reason':why})
                    if why.startswith('BASIS_WINDOW_OUTSIDE_QUALIFIED_48H'):
                        stop_cause='beyond_48h_envelope';stop_loop=True
                    elif why.startswith('BASIS_DAILY_LOCAL_ALLOWANCE_EXHAUSTED'):
                        stop_cause='unattempted_after_budget_stop';stop_loop=True
                    elif why.startswith(('BASIS_ROUTE_STOPPED','BASIS_PROVIDER','BASIS_AUTH','HTTP_401','HTTP_403','HTTP_429')):
                        stop_cause='route_stopped_auth_or_rate';stop_loop=True
                    elif why.startswith(('BASIS_OPERATION_TIMEOUT','BASIS_TRANSPORT_FAILURE','HTTP_5')):
                        transport_failures+=1
                        if transport_failures>=2:
                            stop_cause='provider_transport_timeout';stop_loop=True
            if new_children:todo=new_children+todo
            if stop_loop:break
        if todo:
            if stop_cause is None:stop_cause='operation_deadline_exceeded'
            unattempted_reason='unattempted_after_budget_stop' if stop_cause=='unattempted_after_budget_stop' else stop_cause
            failed.extend({'start_ms':a,'end_ms':z,'attempted':False,'reason':unattempted_reason} for a,z in todo)
    if details_out is not None:
        details_out['stop_cause']=stop_cause
    complete.sort(key=lambda x:x[0]);cursor=start;contiguous=True
    for a,z,_ in complete:
        if a!=cursor:contiguous=False;break
        cursor=z
    ok=not failed and contiguous and cursor==end and bool(complete)
    return complete,failed,handles,ok

def family(name):
    return {'orderflow_read':'footprint','basis_profile':'volume_profile','orderbook_read':'order_book','market_derivatives':'derivatives','screener_run':'independent_discovery','daytrade_opportunity_scan':'independent_discovery','formula_evaluate':'mathematics','indicator_compute':'mathematics'}.get(name,'other')

def normalize_provider_clocks(value):
    # Provider raw JSON is retained with exact original time text alongside normalized UTC milliseconds.
    import re
    def visit(x):
        if isinstance(x,list):return [visit(v) for v in x]
        if not isinstance(x,dict):return x
        out={k:visit(v) for k,v in x.items()}
        raw=x.get('fetchedAt')
        if isinstance(raw,str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z',raw):
            try:
                dt=datetime.fromisoformat(raw.replace('Z','+00:00'))
                out['fetchedAt_original']=raw;out['fetchedAt']=int(dt.timestamp()*1000)
            except ValueError:pass
        return out
    return visit(value)

def observation_summary(value,name):
    if value.get('isError'):return {'status':'unavailable','reason':value.get('reason','provider_error')}
    v=value['items'][0]
    if not isinstance(v,dict):return {'status':'evaluated','note':'Inspect retained provider content; not independently verified.'}
    keys={'symbol','exchange','market','timeframe','requestedMinutes','coveredMinutes','coveredSeconds','coverageComplete','capped','aggregateRows','levelsShown','levelsTotal','bucketSize','from','to','candle','buyVolume','sellVolume','delta','pointOfControl','priceProgress','priceRange','units','notionalFlow','receivedAt','exchangeTimestamp','asOfUtc','fetchedAt','spreadBps','bestBid','bestAsk','depthLimitPerSide','fullBook','historical','executionEstimate','funding','openInterestNotional','openInterestUnits','longShortRatio','topPositionRatio','screened','evaluated','matched','couldNotEvaluate','returned','truncated','universeSize','universeBreadth','providerUpdatedAt','stale','cached','btcDominancePct','ethDominancePct','coverage','evidence','focus','cohort','benchmark','loadFailures','study','name','bars','interpretation','defined','tail','tailTimes','value','last','reduction','series','long','short'}
    result={k:v[k] for k in keys if k in v}
    if 'longShortRatio' not in result and isinstance(v.get('globalLongShort'),dict):
        result['longShortRatio']=v['globalLongShort'].get('longShortRatio',v['globalLongShort'].get('ratio'))
    if 'topPositionRatio' not in result and isinstance(v.get('topPositions'),dict):
        result['topPositionRatio']=v['topPositions'].get('longShortRatio',v['topPositions'].get('ratio'))
    if isinstance(v.get('comparableBands'),list):
        bands=[]
        for b in v['comparableBands']:
            if isinstance(b,dict) and b.get('bps') in (10,25,50,'10','25','50'):
                bands.append({k:b[k] for k in ('bps','bidNotional','askNotional','totalNotional','imbalancePct') if k in b})
        if bands:result['comparableBands']=bands
    if isinstance(v.get('flowSegments'),list):
        result['flowSegmentsCount']=len(v['flowSegments'])
        result['flowSegments']=[{k:seg[k] for k in ('from','to','delta','buyVolume','sellVolume','priceProgress') if k in seg} for seg in v['flowSegments'][:16] if isinstance(seg,dict)]
    if name=='orderflow_read':result['evidence_semantics']='executed trades; provider coverage flags alone do not establish reconciled complete price-level evidence'
    else:result['evidence_semantics']=LIVE_NOTE
    result['available_fields']=list(v);result['status']='evaluated';return result

def table_rows(value):
    """Expose common arrays as independently pageable rows without discarding raw data."""
    if value.get('isError'):return []
    out=[]
    def visit(v,path,depth=0):
        if depth>4:return
        if isinstance(v,dict):
            for k,x in v.items():
                if isinstance(x,(dict,list)):visit(x,path+'.'+k if path else k,depth+1)
        elif isinstance(v,list) and v and all(isinstance(x,dict) for x in v):
            for i,x in enumerate(v):out.append({'status':'evaluated','section':path,'row_index':i,'symbol':x.get('symbol','specialist_row'),'values':x})
    for i,v in enumerate(value.get('items',[])):visit(v,'item'+str(i))
    return out

def audit(store,run_id,cutoff,manifest_sha,review,report_handles,*,native_sources=False):
    """Audit acquisition responsibility, not professional correctness. Never gate publication."""
    observed={};by_family={};used=set(report_handles)
    for p in store.root.glob('*.json'):
        try:
            obj=store.load(p.stem);prov=obj['provenance']
            if prov.get('run_id')!=run_id or prov.get('cutoff_ms')!=cutoff or prov.get('manifest_sha256')!=manifest_sha:continue
            tool=prov.get('tool');name=prov.get('name') if tool=='basis_specialist' else tool
            if native_sources and tool in ('collector_market','collector_cards','native_l2_depth','normalized_positioning_snapshot','targeted_positioning','broad_positioning_survey'):
                for row in obj.get('rows',[]):
                    if tool in ('collector_market','collector_cards'):
                        quality=row.get('quality')
                        status='provider_complete_unreconciled' if quality=='observed_contiguous_not_reconciled' else 'partial' if quality=='partial' else 'unavailable'
                        families=['executed_flow']
                        if tool=='collector_cards' and row.get('lane')!='flow':
                            families.append('volume_profile')
                            if row.get('levels') is not None:families.append('footprint')
                        source='collector'
                    else:
                        status='evaluated' if row.get('status')=='evaluated' else 'unavailable'
                        families=['order_book' if tool=='native_l2_depth' else 'derivatives'];source='native_binance'
                    for fam in families:
                        st=status
                        if fam=='volume_profile' and not row.get('profile_available'):st='unavailable'
                        rec={'handle':p.stem,'family':fam,'name':tool,'symbol':row.get('symbol'),'status':st,'reused':True if source=='collector' else False,'bound_to_report':p.stem in used,'source':source}
                        observed.setdefault(p.stem,[]).append(rec);by_family.setdefault(fam,[]).append(rec)
                continue
            if tool not in ('basis_specialist','basis_profile'):continue
            fam=family(name);rec={'handle':p.stem,'family':fam,'name':name,'symbol':prov.get('arguments',{}).get('symbol',prov.get('symbol')),'status':prov.get('specialist_status','unknown'),'reused':bool(prov.get('reused')),'bound_to_report':p.stem in used}
            observed.setdefault(p.stem,[]).append(rec);by_family.setdefault(fam,[]).append(rec)
        except (OSError,ValueError,TypeError,KeyError):continue
    required=['volume_profile','footprint','independent_discovery','order_book','derivatives'];entries=[]
    review=review or []
    if not isinstance(review,list):review=[]
    for item in review:
        if not isinstance(item,dict) or item.get('family') not in required or not isinstance(item.get('scope'),str):continue
        fam=item['family'];handles=item.get('handles',[]);handles=handles if isinstance(handles,list) else []
        valid=[v for h in handles if isinstance(h,str) for v in observed.get(h,[]) if v['family']==fam and (not item.get('symbol') or v['symbol']==item['symbol'])]
        reason=str(item.get('reason',''))[:600];state='omitted_or_unsubstantiated'
        if valid:
            states={v['status'] for v in valid}
            if states&{'complete_reconciled','evaluated'}:state='acquired_or_reused'
            elif 'provider_complete_unreconciled' in states:state='acquired_unreconciled' 
            elif states&{'partial','provider_complete_discrepant'}:state='partial'
            else:state='attempted_unavailable'
        elif reason and item.get('disposition') in ('not_applicable','established_unavailable','owner_disabled'):
            state='declared_exception_requires_review'
        entries.append({'scope':item['scope'][:200],'family':fam,'status':state,'handles':[v['handle'] for v in valid],'reason':reason})
    for fam in required:
        if not any(e['scope']=='run' and e['family']==fam for e in entries):
            vals=by_family.get(fam,[]);entries.append({'scope':'run','family':fam,'status':'attempts_present_but_review_missing' if vals else 'omitted_or_unsubstantiated','handles':[v['handle'] for v in vals]})
    benchmarks=[]
    for sym in ('BTCUSDT','ETHUSDT'):
        for fam in ('volume_profile','footprint'):
            vals=[v for v in by_family.get(fam,[]) if v['symbol']==sym]
            exception=next((e for e in entries if e['scope']=='benchmark:'+sym and e['family']==fam and e['status']=='declared_exception_requires_review'),None)
            benchmarks.append({'symbol':sym,'family':fam,'status':'evidence_recorded' if vals else 'declared_exception_requires_review' if exception else 'omitted_or_unsubstantiated','handles':[v['handle'] for v in vals]})
    return {'responsibilities':entries,'benchmark_coverage':benchmarks,'attempts':[v for vals in observed.values() for v in vals],'note':'Nonblocking audit. Acquisition handles verify attempts, not relevance, completeness of promoted-finding declarations, or analytical quality.'}


def operation_identity_key(
    *,
    venue,
    market,
    symbol,
    tool_name,
    contract=None,
    lane=None,
    start_ms=None,
    end_ms=None,
    bucket=None,
    size=None,
    side=None,
    method_version='v1',
    unit_convention='quote',
    is_live_snapshot=False,
    ttl_bucket=None,
):
    """Full cache/operation identity hash per Blueprint §3.4."""
    payload = {
        'venue': str(venue).lower(),
        'market': str(market).lower(),
        'symbol': str(symbol).upper(),
        'contract': contract,
        'tool_name': tool_name,
        'lane': lane,
        'start_ms': start_ms,
        'end_ms': end_ms,
        'bucket': bucket,
        'size': size,
        'side': side,
        'method_version': method_version,
        'unit_convention': unit_convention,
        'is_live_snapshot': bool(is_live_snapshot),
        'ttl_bucket': ttl_bucket if is_live_snapshot else None,
    }
    return keyhash(payload)


def basis_health_snapshot(private_root, settings=None, *, now_s=None):
    """Read-only route health snapshot (Blueprint §3.7).
    Never triggers a chargeable network probe and never exposes secrets.
    """
    root = Path(private_root)
    now = float(time.time() if now_s is None else now_s)
    p = policy({'basis_policy': settings or {}})
    # Check credential presence read-only without returning secrets
    def _has_alias(alias):
        if not alias:
            return False
        vp = p['vault_files'].get(alias)
        try:
            val = (Path(vp).read_text(encoding='utf-8-sig') if vp else os.environ.get(alias, '')).strip()
            return bool(val and not any(c in val for c in '\r\n'))
        except OSError:
            return False

    prim_ok = _has_alias(p['key_alias'])
    sec_ok = _has_alias(p['secondary_key_alias']) if (p['allow_auth_failover'] and p['secondary_key_alias']) else False
    creds_ok = prim_ok or sec_ok

    daily_path = root / 'daily.json'
    ledger_corrupt = False
    daily_data = {}
    if daily_path.exists():
        try:
            daily_data = json.loads(daily_path.read_text(encoding='utf-8'))
            if not isinstance(daily_data, dict):
                ledger_corrupt = True
        except (OSError, ValueError, TypeError):
            ledger_corrupt = True

    day = utc_day()
    if not ledger_corrupt and daily_data.get('day') == day:
        used = int(daily_data.get('seed', 0)) + int(daily_data.get('http_attempts', 0))
        cooldown_until = float(daily_data.get('cooldown_until', 0))
    else:
        used = int(p['prior_usage_today']) if p['prior_usage_utc_day'] == day else 0
        cooldown_until = 0.0

    rem_total = None if ledger_corrupt else max(0, p['daily_http_limit'] - used)
    rem_research = None if ledger_corrupt else max(0, p['daily_http_limit'] - p['c05_reserve_http'] - used)

    affected = []
    eb_path = root / 'endpoint_breakers.json'
    if eb_path.exists():
        try:
            eb = json.loads(eb_path.read_text(encoding='utf-8'))
            if isinstance(eb, dict):
                for tool_name, ent in sorted(eb.items()):
                    if isinstance(ent, dict) and now < float(ent.get('open_until', 0)):
                        affected.append(tool_name)
        except (OSError, ValueError, TypeError):
            pass

    if ledger_corrupt:
        state, reason = 'ledger_corrupt', 'daily.json unreadable; chargeable requests blocked, native/cache usable'
    elif not creds_ok:
        state, reason = 'credentials_unavailable', 'no authorized Basis credential present; native research remains active'
    elif now < cooldown_until:
        state, reason = 'cooldown', 'provider cooldown active across processes'
    elif rem_total is not None and rem_total <= 0:
        state, reason = 'exhausted', 'daily local HTTP allowance exhausted'
    elif affected:
        state, reason = 'degraded_endpoint', f'endpoint circuit breaker open for: {", ".join(affected)}'
    else:
        state, reason = 'healthy', 'route ready; re-check at dispatch'

    return {
        'schema': 'openbot-basis-health-v1',
        'state': state,
        'affected_capabilities': affected,
        'as_of_ms': int(now * 1000),
        'daily_http_limit': p['daily_http_limit'],
        'c05_reserve_http': p['c05_reserve_http'],
        'remaining_total': rem_total,
        'remaining_research': rem_research,
        'cooldown_until': cooldown_until if now < cooldown_until else 0.0,
        'safe_reason': reason,
        'probe_executed': False,
        'non_equivalence_note': 'Direct Basis observations and native fallbacks are non-equivalent; never silently substitute required specialist gates.',
    }


def select_qualified_observation(records, *, need_class='specialist_enhanced', now_ms=None, max_age_ms=None):
    """Select the best qualified observation while preserving immutable historical lineage (Blueprint §3.4).
    - Never overwrites or discards historical records (returns full retained_lineage).
    - For live observations, selects fresher qualified record regardless of provider rank.
    - For specialist_required, refuses to silently downgrade to native fallback.
    - Partial -> qualified progression is recognized as recovery, not false conflict.
    """
    if need_class not in EVIDENCE_NEED_CLASSES:
        raise ValueError(f'invalid evidence need class: {need_class}')
    valid = []
    recovered_from_partial = False
    has_partial = False
    for r in (records or []):
        if not isinstance(r, dict):
            continue
        st = r.get('status')
        if st in ('partial', 'incomplete'):
            has_partial = True
            continue
        if st not in ('qualified', 'evaluated', 'complete_reconciled', 'measured', 'ok'):
            continue
        obs_ms = r.get('live_observed_ms') if r.get('live_observed_ms') is not None else r.get('observed_ms')
        if type(obs_ms) is not int or obs_ms < 0:
            continue
        if now_ms is not None:
            if obs_ms > now_ms:
                continue
            if max_age_ms is not None and (now_ms - obs_ms) > max_age_ms:
                continue
        if need_class == 'specialist_required' and r.get('source_kind') != 'basis_direct':
            continue
        valid.append((obs_ms, r))
    if not valid:
        return {
            'status': 'unresolved' if need_class == 'specialist_required' else 'unavailable',
            'selected': None,
            'need_class': need_class,
            'recovered_from_partial': False,
            'retained_lineage_count': len(records or ()),
            'reason': 'specialist_required_unavailable_no_downgrade' if need_class == 'specialist_required' else 'no_qualified_observation',
        }
    if has_partial:
        recovered_from_partial = True
    # Freshest qualified observation wins (freshness/qualification, not provider rank)
    valid.sort(key=lambda pair: pair[0], reverse=True)
    chosen = valid[0][1]
    return {
        'status': 'qualified',
        'selected': chosen,
        'need_class': need_class,
        'recovered_from_partial': recovered_from_partial,
        'retained_lineage_count': len(records or ()),
        'provenance_non_equivalent': chosen.get('source_kind') != 'basis_direct',
    }


def classify_profile_reconciliation(
    *,
    observed_volume,
    expected_total_volume,
    missing_decisive_bins=False,
    truncated_or_capped=False,
    segment_overlap_or_conflict=False,
    method_mismatch=False,
    rel_tol=1e-6,
    near_threshold=0.99,
):
    """Diagnostic profile reconciliation classification (Blueprint §3.4).
    - Preserves complete_reconciled under exact tolerance.
    - Emits near_reconciled strictly as a distinct diagnostic classification (NEVER equivalent to complete_reconciled).
    - Rejects near_reconciled whenever decisive price-level bins are missing, truncation/caps occurred,
      segments overlap/conflict, methods mismatch, or denominator is unknown/non-positive.
    """
    if method_mismatch:
        return {'canonical_status': 'unreconciled', 'diagnostic_status': 'method_mismatch', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': None, 'reason': 'segment_method_or_bucket_mismatch'}
    if segment_overlap_or_conflict:
        return {'canonical_status': 'unreconciled', 'diagnostic_status': 'segment_conflict', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': None, 'reason': 'overlapping_or_conflicting_segments'}
    if expected_total_volume is None or observed_volume is None:
        return {'canonical_status': 'unreconciled', 'diagnostic_status': 'unknown_denominator', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': None, 'reason': 'missing_volume_denominator'}
    try:
        obs = float(observed_volume)
        exp = float(expected_total_volume)
    except (TypeError, ValueError):
        return {'canonical_status': 'unreconciled', 'diagnostic_status': 'invalid_numeric', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': None, 'reason': 'non_numeric_volume'}
    if not (math.isfinite(obs) and math.isfinite(exp)) or exp <= 0 or obs < 0:
        return {'canonical_status': 'unreconciled', 'diagnostic_status': 'invalid_denominator', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': None, 'reason': 'nonpositive_or_nonfinite_denominator'}

    ratio = obs / exp
    if not missing_decisive_bins and not truncated_or_capped and math.isclose(obs, exp, rel_tol=rel_tol, abs_tol=1e-9):
        return {'canonical_status': 'complete_reconciled', 'diagnostic_status': 'complete_reconciled', 'equivalent_to_complete_reconciled': True, 'coverage_ratio': round(ratio, 8), 'reason': 'exact_reconciliation'}
    if missing_decisive_bins:
        return {'canonical_status': 'unreconciled', 'diagnostic_status': 'missing_decisive_bins', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': round(ratio, 6), 'reason': 'decisive_price_level_bins_missing'}
    if truncated_or_capped:
        return {'canonical_status': 'unreconciled', 'diagnostic_status': 'truncated_or_capped', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': round(ratio, 6), 'reason': 'row_cap_or_truncation_detected'}
    if near_threshold <= ratio <= (2.0 - near_threshold):
        return {'canonical_status': 'unreconciled', 'diagnostic_status': 'near_reconciled', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': round(ratio, 6), 'reason': 'diagnostic_near_coverage_only_not_complete_reconciled'}
    return {'canonical_status': 'unreconciled', 'diagnostic_status': 'incomplete_coverage', 'equivalent_to_complete_reconciled': False, 'coverage_ratio': round(ratio, 6), 'reason': 'below_near_reconciled_threshold'}

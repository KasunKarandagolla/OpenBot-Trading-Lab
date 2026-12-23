"""Executed ONLY inside an operator-qualified isolated container; never import as host evaluator."""
import ast
import inspect
import json
import math
import statistics
import sys
import comp01_core as core
import c03_math as cm

SAFE_NAMES={'abs':abs,'all':all,'any':any,'bool':bool,'dict':dict,'enumerate':enumerate,'float':float,'int':int,
            'len':len,'list':list,'max':max,'min':min,'range':range,'reversed':reversed,'round':round,'set':set,
            'sorted':sorted,'str':str,'sum':sum,'tuple':tuple,'zip':zip,'isinstance':isinstance}
MATH={n:getattr(math,n) for n in ('log','log1p','exp','sqrt','isfinite','fabs','floor','ceil','sin','cos')}
STATS={n:getattr(statistics,n) for n in ('mean','median','stdev','pstdev','quantiles','variance')}
RAW_HELPERS={n:getattr(core,n) for n in ('returns_at','efficiency_at','block_table','episode_metrics','range_at','rolling_range_percentile','atr_pct','vwap','vol_split','broad_summary','population_transitions','quantiles','oi_changes','funding_summary','closed_bars')}
RAW_HELPERS.update({n:getattr(cm,n) for n in ('wilder_atr','signed_efficiency','strict_swings_causal','frozen_range_chronology','lag_trained_residual_split','reference_distance')})
RAW_HELPERS.update(range_at=cm.range_with_time,episode_metrics=cm.episode_with_time,pearson_corr_beta=cm.pearson_aligned,anchored_vwap=cm.anchored_vwap,nearest_pivot_references=cm.nearest_pivot_references)
CORE_OP_NAMES=frozenset(RAW_HELPERS.keys())
METHODS={'get','items','keys','values','append','extend','copy','count','index','add','update','setdefault','sort','join','startswith','endswith','lower','upper'}
ALLOWED=(ast.Module,ast.Expr,ast.Assign,ast.AugAssign,ast.For,ast.While,ast.If,ast.Break,ast.Continue,ast.Pass,
         ast.FunctionDef,ast.Return,ast.arguments,ast.arg,ast.Lambda,ast.Call,ast.keyword,ast.Name,ast.Constant,
         ast.List,ast.Tuple,ast.Dict,ast.Set,ast.ListComp,ast.DictComp,ast.SetComp,ast.GeneratorExp,ast.comprehension,
         ast.Attribute,ast.Subscript,ast.Slice,ast.BinOp,ast.UnaryOp,ast.BoolOp,ast.Compare,ast.IfExp,ast.Starred,
         ast.Load,ast.Store,ast.Add,ast.Sub,ast.Mult,ast.Div,ast.FloorDiv,ast.Mod,ast.Pow,ast.UAdd,ast.USub,
         ast.Not,ast.And,ast.Or,ast.Eq,ast.NotEq,ast.Lt,ast.LtE,ast.Gt,ast.GtE,ast.Is,ast.IsNot,ast.In,ast.NotIn)


def _bind_cutoff(fn,worker_cutoff_ms):
    sig=inspect.signature(fn)
    has_cutoff='cutoff_ms' in sig.parameters
    def _wrapped(*args,**kwargs):
        if has_cutoff:
            if 'cutoff_ms' in kwargs and kwargs['cutoff_ms'] is not None:
                if type(kwargs['cutoff_ms']) is not int or kwargs['cutoff_ms']>worker_cutoff_ms:
                    raise ValueError('cutoff_ms cannot exceed run cutoff')
            else:
                # Only inject cutoff_ms if not already bound positionally
                try:
                    ba=sig.bind_partial(*args,**kwargs)
                    if 'cutoff_ms' not in ba.arguments:
                        kwargs['cutoff_ms']=worker_cutoff_ms
                    elif ba.arguments['cutoff_ms'] is not None and (type(ba.arguments['cutoff_ms']) is not int or ba.arguments['cutoff_ms']>worker_cutoff_ms):
                        raise ValueError('cutoff_ms cannot exceed run cutoff')
                except TypeError:
                    pass
        return fn(*args,**kwargs)
    return _wrapped


class _SafeCoreFacade:
    """Bounded read-only facade exposing approved canonical operations without module/reflection escape."""
    __slots__=('_ops',)
    def __init__(self,ops):
        object.__setattr__(self,'_ops',dict(ops))
    def __getattribute__(self,name):
        if name.startswith('_'):
            raise AttributeError('private attribute forbidden')
        ops=object.__getattribute__(self,'_ops')
        if name not in ops:
            raise AttributeError(f'unapproved core operation: {name}')
        return ops[name]
    def __setattr__(self,name,value):
        raise AttributeError('core facade is immutable')
    def __delattr__(self,name):
        raise AttributeError('core facade is immutable')
    def __repr__(self):
        return '<SafeCoreFacade>'


def build_core_facade(worker_cutoff_ms):
    bound={name:_bind_cutoff(fn,worker_cutoff_ms) for name,fn in RAW_HELPERS.items()}
    return _SafeCoreFacade(bound),bound


def validate(code):
    if not isinstance(code,str) or len(code)>32000:raise ValueError('code size limit')
    tree=ast.parse(code,mode='exec')
    for node in ast.walk(tree):
        if not isinstance(node,ALLOWED):raise ValueError('unsupported syntax: '+type(node).__name__)
        if isinstance(node,ast.Name):
            if node.id.startswith('_'):raise ValueError('private name forbidden')
            if node.id=='core' and isinstance(node.ctx,ast.Store):raise ValueError('rebinding core facade forbidden')
        if isinstance(node,ast.arg) and (node.arg.startswith('_') or node.arg=='core'):raise ValueError('private or reserved argument forbidden')
        if isinstance(node,ast.FunctionDef) and (node.name.startswith('_') or node.name=='core' or node.decorator_list):raise ValueError('function declaration forbidden')
        if isinstance(node,ast.Attribute):
            is_core_op=(isinstance(node.value,ast.Name) and node.value.id=='core' and node.attr in CORE_OP_NAMES)
            if node.attr not in METHODS and not is_core_op:
                raise ValueError('attribute not allowed: '+node.attr)
    return tree


def execute_payload(payload):
    cutoff_ms=payload['cutoff_ms']
    facade,bound=build_core_facade(cutoff_ms)
    env={'__builtins__':SAFE_NAMES,**MATH,**STATS,**bound,'core':facade,'data':payload['data'],'cutoff_ms':cutoff_ms}
    for k in ('spot_data','metadata','positioning_data','snapshots','inputs'):env[k]=payload.get('extra',{}).get(k,{})
    exec(compile(validate(payload['code']),'<c03-math>','exec'),env,env)
    if 'result' not in env:raise ValueError('assign result to a JSON object keyed by requested symbol')
    return env['result']


def main():
    payload=json.loads(sys.stdin.buffer.read(128*1024*1024+1))
    res=execute_payload(payload)
    raw=json.dumps(res,allow_nan=False,ensure_ascii=False,separators=(',',':')).encode()
    if len(raw)>4*1024*1024:raise ValueError('result size limit')
    sys.stdout.buffer.write(raw)

if __name__=='__main__':
    try:main()
    except Exception as exc:
        sys.stderr.write(f'{type(exc).__name__}: {str(exc)[:500]}\n');sys.exit(1)

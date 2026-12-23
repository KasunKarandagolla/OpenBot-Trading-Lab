"""Read-only views of qualified artifacts. Paths refer to original, never reindexed JSON.
Projection is not evidence promotion; the full immutable source remains available.
"""
import json
import re

DEFAULT_BYTES = 16000
PATH = re.compile(r'^[A-Za-z0-9_:-]+(?:\.[A-Za-z0-9_:-]+)*$')


def size(obj):
    return len(json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2).encode('utf-8'))


def exact(obj, path):
    if not isinstance(path,str) or not PATH.fullmatch(path): raise ValueError('invalid exact field path')
    for part in path.split('.'):
        if isinstance(obj,list):
            if not part.isascii() or not part.isdecimal(): raise ValueError('list index must be nonnegative integer')
            obj=obj[int(part)]
        elif isinstance(obj,dict): obj=obj[part]
        else: raise KeyError(part)
    return obj


def symbol_paths(data, symbol):
    # Return matching objects with original array indexes, including specialist items.
    matches=[]
    def walk(x,p):
        if isinstance(x,dict):
            if x.get('symbol')==symbol:
                matches.append((p,x)); return
            for k,v in x.items():
                if isinstance(v,(dict,list)): walk(v,f'{p}.{k}' if p else k)
        elif isinstance(x,list):
            for i,v in enumerate(x): walk(v,f'{p}.{i}' if p else str(i))
    walk(data,'')
    return matches


def project(data, *, handle, meta, symbol=None, fields=None, full=False):
    if type(full) is not bool: raise ValueError('full must be boolean')
    if full and (symbol is not None or fields is not None): raise ValueError('full cannot be combined with projection')
    if symbol is not None and (not isinstance(symbol,str) or not re.fullmatch(r'[A-Z0-9]{2,30}',symbol)): raise ValueError('invalid symbol')
    if fields is not None and (not isinstance(fields,list) or not 1<=len(fields)<=64 or any(not isinstance(f,str) or not PATH.fullmatch(f) for f in fields) or len(set(fields))!=len(fields)): raise ValueError('fields must be unique exact paths (1–64)')
    if full: return data
    if symbol is None and fields is None and size(data)<=DEFAULT_BYTES: return data
    result={'handle':handle,'view':'projection','source_sha256':meta.get('sha256'),'eligible':meta.get('eligible',False),'status':meta.get('status'),'observed_ms':meta.get('observed_ms'),'cutoff_ms':meta.get('cutoff_ms'),'original_bytes':size(data),'coverage':data.get('coverage'),'note':'Paths are exact original artifact paths; omitted fields are not absent evidence. Use symbol, fields, or explicit full=true if necessary.'}
    if symbol is None and fields is None:
        result.update(view='summary',top_level_keys=list(data),row_count=len(data['rows']) if isinstance(data.get('rows'),list) else None)
        return result
    matches=[('',data)] if symbol is None else symbol_paths(data,symbol)
    values=[]; missing=[]
    for base,obj in matches:
        if fields is None:
            values.append({'path':base or '$','value':obj})
        else:
            for f in fields:
                p=f'{base}.{f}' if base else f
                try: values.append({'path':p,'value':exact(obj,f)})
                except (KeyError,IndexError,ValueError): missing.append(p)
    result.update(symbol=symbol,match_count=len(matches),values=values,missing_paths=missing)
    if size(result)>DEFAULT_BYTES and fields is None:
        result.pop('values'); result.update(view='symbol_index',matches=[{'path':p or '$','keys':list(o) if isinstance(o,dict) else None} for p,o in matches],note='Matching rows exceed compact response budget; request exact relative fields or original absolute paths. No silent truncation.')
    return result
